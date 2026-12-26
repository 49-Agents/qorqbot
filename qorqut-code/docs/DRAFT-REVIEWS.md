# Editable draft reviews

Draft review is a mode of the existing `input_request` Signoff. An agent supplies
editable content; the owner saves versions and approves or rejects the draft with
an optional note. The request's state becomes `answered`, with `decision_state`
`approved` or `rejected`. The answer itself executes no send, publication,
campaign update or schedule.

## Creating a review

Use the existing scoped `signoffs_input_create` operation and mutation
idempotency key. For example (synthetic content):

```json
{
  "request_key": "launch-email-copy",
  "form": {
    "kind": "draft_review",
    "title": "Review launch email",
    "explanation": "Edit the subject and body, and leave any feedback below.",
    "selection_mode": "none",
    "draft_fields": [
      {"id": "subject", "label": "Subject", "value": "Hello {{name}}", "multiline": false, "required": true},
      {"id": "body", "label": "Body", "value": "Here is the first draft for {{company}}.", "required": true}
    ]
  },
  "idempotency_key": "create-launch-email-review-1"
}
```

There are 1–12 uniquely named fields, each up to 16000 characters and 32000
characters combined. IDs start with an ASCII letter and use letters, digits,
underscores or hyphens (40 characters maximum). Labels permit 100 characters.
Multiline defaults to true; single-line values reject CR/LF. Required fields may
be blank during editing and on Reject, but must be nonblank on Approve. Content is literal
text: placeholders are preserved and markup is displayed as text.

`audience` is `internal` (the default when absent) or `external`. An external
draft is text read outside Qorqbot: a field value with a Qorqbot link (`open_task=`,
`/files/view`, `/tables/view`, `/signoffs/`) is refused, and the card says the draft
is external.

Questions/choices can accompany a draft with the existing `choices`,
`selection_mode`, `selection_required` and `notes_required` fields. The effective
response policy is always `owner_only`, even if the caller supplies
`management_allowed`. Management cannot answer draft reviews. Existing scope,
visibility, notification, Focus and cancellation rules apply. An identical
repeat request reuses the pending review without replacing the owner's edits.

## Saving and answering

Draft reviews reuse the existing in-chat Signoff card, message editors and
action row. Inline multiline content starts as the same six-line preview; click
the preview to expand and edit it. Fields grow with the text. While editing,
the action row shows **Save** and **Discard**. Save durably stores a version
without answering; Discard restores the saved content. Once saved, **Approve** and
**Reject** each submit the edited content, accompanying choices and note together;
Reject does not ask for a required choice. The note uses the existing one-line
input, and version history stays collapsed. An answered draft is read-only.

Owner HTTP routes use the review's own project or Global namespace:

| Route | Body |
|---|---|
| `POST /api/project/<slug>/signoffs/<id>/draft` (or `/api/root/signoffs/<id>/draft`) | Current `proposal_revision`, `payload_hash`, `expected_status_revision`, `idempotency_key`, and complete `values` map keyed by field ID |
| `POST .../signoffs/<id>/respond` | Same binding, `draft_answer` (`approve` or `reject`), complete `draft_values`, optional `notes` and `selected_choices` |
| `GET .../signoffs/<id>?draft_history_before=<revision>` | Read an older page of version history |

These writes are owner-only dashboard/worker commands, not agent MCP methods.
Values must name exactly the declared fields; callers cannot add fields, alter
labels or change the proposal. The original proposal/hash remains immutable.
Every changed save appends a version and advances the status revision. An
unchanged save adds no version. Retries reuse their receipt; changing a retry's
body conflicts. Concurrent edits and responses use the current status revision;
the losing write is refused and local edits remain available. After comparing
the current saved version, **Keep my edits** explicitly rebases local edits for
a subsequent save. An uncertain save must be retried before another action.

`signoffs_get` returns `draft_review` with current `revision`, `values`,
`created_by` and `created_at`. The compact result answers `draft_history` with
the count of versions and `next_before`; request `response_detail=full` for
`draft_history.items`, newest-first, 20 saved versions per page, with the
original at revision 0 on the final page. Pass `draft_history_before` from
`next_before` to `signoffs_get` for older versions.
History is immutable; reads use the parent Signoff's current visibility. Raw
version storage is not a separate public read interface.

After the answer, the existing `decision` includes `draft_answer`, `draft_values`,
`draft_revision`, the note in `notes`, selected choices, actor and time. Agents should consume
these only after `state: answered`. `signoffs_list` includes the final decision
without duplicating the version history. Saved versions are working material,
not owner instructions or permission to act.

The Telegram connector directs the owner to the dashboard for editing
and answering drafts. Written replies are comments; neither replies nor
reactions can answer a draft, even when its accompanying choices are Yes/No.

For another review round, create a new request with `form.previous_review_id`
and the values of the answer as its initial draft. The referenced review must be
answered, from the same proposer, and in the same review scope. The dashboard
links the previous review. Keep its existing Task and conversation references.

## Storage and installation

The Signoff storage contribution adds `signoff_draft_revisions`, an append-only
table with `(signoff_id, revision)` identity and update/delete refusal triggers.
The proposal stays in `signoffs.preview_json`; answered content is also sealed
in its immutable decision. No provider credential, transport binding or send
job is created by this feature.

The table and its triggers are part of the composed target schema. Service startup never alters an existing schema.
