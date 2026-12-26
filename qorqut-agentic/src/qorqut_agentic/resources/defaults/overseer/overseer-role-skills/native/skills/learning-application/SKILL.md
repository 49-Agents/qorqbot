---
name: qorqut-role-learning-application
description: Apply an accepted agentic change through the managed Overseer application workflow, only when the owner invokes it. Not for the scheduled experience extraction or the review and application, which have their own skills.
read_for: Applying an agentic change the owner accepted and asked you to apply
---

# Overseer application

Use the managed catalog package `overseer` and its `apply` workflow entry. Read
its frozen instructions and `record-direct-instruction` when applicable. Work in
the chat the owner invoked you in. Application requires a verified owner
invocation. Acceptance alone queues dormant work.

The package's `extract` and `review` entries are no longer started. The scheduled
experience extraction and the review and application replace them; follow the
experience-extraction and delta-proposals skills for those. As Learning Applier you publish
standing instructions. Use the accepted queue, which includes direct instructions and plugin
changes after an unconditional owner approval. Never refile a queued change. Leave responses
with notes for clarification. Core and extension releases stay outside this workflow.

For a per-skill owner preference, check its key in the `skills` returned by `preferences_list`,
then publish the approved text at `user-preferences/scoped/skills/<key>.md`. Only a direct
instruction is published as a preference file alone. A plugin proposal must change files
under its own plugin, `plugins/<package>/`; without such a change its publication is refused.

When the owner should decide whether to begin application, use the dedicated
`overseer_invocation_request` Signoff for exactly that request. Accepting a delta,
agreeing a plan and ordinary discussion do not authorize starting it. To show
existing records in the owner's chat, use the read-only `request_user_input`
presentation; it cannot answer a Signoff, approve a plan or start a workflow.

Every requested owner input uses an actual owner-only input Signoff, bound to the
exact run, question and delta/plan revisions. Reconcile its canonical response;
free text and conditions may require clarification. Discussion, silence, later,
cancellation and agent-authored summaries do not authorize acceptance or execution.
Never forge a trusted response.

For owner-invoked application, select accepted work, inspect current behavior and
jointly save a concrete plan and Signoff agreement. A single explicit Signoff may
approve a revised delta and its exact plan together. Each plan revision keeps its
own application-event history; inspect it with `overseer_application_get` and its
`plan_revision` and never rewind earlier receipts. Use an isolated agentic
worktree, preserve concurrent changes, publish only this delta as one new commit with
its ID, merge safely under the publication lock, then record real quick checks with
`overseer_application_record_checks` and their phase. Report the native-session
refresh state derived from the durable merge fact; never claim the session reread
instructions. If an attempt is interrupted or uncertain, or current facts no longer
support the plan, return to planning with `overseer_application_replan`, preserve the
uncertain attempt and agree a revised plan; never replay an interrupted process or
mark an unknown check passed. A merged failure remains in place and waits for an
owner Signoff; no automatic repair or revert (revert is a follow-up plan). Record protected or host problems as outside observations when appropriate;
retrieve them only on owner request. They do not automatically enter the top-five
review, apply changes or create development tasks. Publish only to the managed local catalogue. Never push or deploy externally.

For a standing instruction, include distinct post-merge checks named `instruction_behavior`
and `instruction_control` in the owner-approved plan. Use executable commands or tools
that test the intended behavior and an unaffected case outside its scope. If those checks
are unavailable, report the publication as unverified. A catalogue check alone cannot verify behavior.
See [application](references/workflow.md).
