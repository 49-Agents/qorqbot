# How an owner instruction reaches a future session

**The Learning Applier publishes standing instructions.** Ordubashy captures explicit requests and reports progress. Other agents can suggest improvements. The owner decides what to adopt, when to begin application and whether the plan is acceptable.

The owner’s personal record stays in Context. The application stores references to explicit directions and an append-only record of their review in Operations. The installed catalogue remains the source for standing instructions. Raising a flare, approving an idea, and emitting a prompt never prove that an instruction was implemented correctly.

## Routing

| Input | Where to keep it |
|---|---|
| A correction to the owner's address | Update the relevant Context field through personal_set. Verify publication before reporting it saved. |
| A change for one draft or a stop on current work | Preserve it on that work and follow it there. Respect existing authority and stop controls. |
| A future preference | Record the relevant span of the original owner message for review. |
| An error, tool failure or complaint | Raise a flare for investigation. Keep any explicit future direction separate. |

The coordinator reads the complete original, including surrounding restrictions. Other workers relay a reference. Only the owner and the configured coordinator in person can use the intake and review reads. Neither a scope hint nor the recorded text confers a permission. These tools do not parse all incoming text automatically.

## Operations

The following examples are request bodies for the Global operations of the same name. Use the established request options and a stable idempotency key for writes. The installation owner can use the authenticated dashboard endpoint `POST /root/operations/<operation>`. There is no new dashboard screen.

1. Use `owner_directive_capture` with the original owner message ID from `conversation_history_get`. For an installation-owner Signoff, use `submission:<submission_id>` for a comment, decision feedback or top-level response notes. For one grouped answer, use `submission:<submission_id>:answer:<index>` with its zero-based position in the submitted answers. Select text only from that answer’s notes. Generated prompts and choice labels are excluded. A Signoff note showing the same original text resolves to the same submission. Offsets count Unicode code points from zero and the end is exclusive. This example selects the full sentence “Use short replies.” Keep private values out of both the scope and the proposed wording. The owner reviews this wording and it can reach the application queue.

   ```json
   {"source_id":"chat:<turn-id>","clause_start":0,"clause_end":18,"scope_hint":"internal chat replies","proposed_rule":"Keep internal chat replies short."}
   ```

   The response includes the directive ID and the Signoff ID. Repeating the same request reuses both. Omitting `proposed_rule` keeps a private pending reference until the wording is supplied. The original stays in its source store. If access is lost, the private reference is hidden.

2. The owner chooses Approve or Reject on the Signoff. Approval without notes queues the change for the Learning Applier on the next reconciliation pass, normally within a minute. A weekly plugin proposal uses its existing approval request. Notes with an approval require clarification. Ordubashy can resubmit revised wording on the same source and span. The Learning Applier can revise a weekly proposal on its existing thread. Core and extension changes keep their separate release process.

3. The owner starts the Overseer application and agrees to the specific plan. The Learning Applier publishes through the managed executor. No one has to log a receipt. For a correction, Ordubashy supplies `replaces_id` at capture. The previous instruction remains in effect until the approved replacement is published.

4. Use `owner_directives_list` with `pending_only` to find open requests. Follow `next_offset` even on empty pages. Use `instruction_progress_get` with `subject_kind` and `subject_id` to see one status and the dates of its transitions. For a weekly proposal, use `proposal` and its proposal ID.

   ```json
   {"subject_kind":"directive","subject_id":"<directive-id>"}
   ```

| Status | Evidence |
|---|---|
| Pending | A captured request is waiting for a decision or clarification. |
| Approved | The owner accepted the wording. Application still requires owner authorization. |
| Published | The managed merge matches the approved application, revision, plan and file set. A plugin change must touch its installed package. |
| Verified | Post-merge checks passed on the same commit and tree, including distinct executable cases named `instruction_behavior` and `instruction_control`. |
| Rejected | The owner declined the proposal. |
| Withdrawn | The approved replacement was published. |

A catalogue check alone leaves the instruction at Published. Review the actual behavior and control checks in the plan. Status records historical evidence and cannot establish that a running session reloaded its instructions.

## Upgrade and deployment

The ordered `instruction_receipts` migration adds the private `owner_directives` and `instruction_receipts` tables and blocks direct updates and deletes. A rollback refuses to discard this history even when forced. Existing installations need the usual offline upgrade and matching host and instruction versions. Preserve any existing records.

No old observation becomes a directive automatically. Before you upgrade, compare the installed profile assignment and authored overrides with the new defaults, and identify active restrictions formerly recovered from complaint summaries. Confirm the original owner source and keep each restriction with its work. Never replace the installed universal preferences with the seed.

Personal record edits still publish in queue order. A removal targeting an earlier queued addition is bound to the already queued event IDs. It may take a later queue turn to publish. Check the final value and do not reuse a withdrawn value while waiting. Removal changes the current record and does not erase prior Git, evidence or transcript history.
