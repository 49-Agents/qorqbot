# Domain Integration

`register_project_domains(registry, application, paths, *, catalog, agent_resolver, clock=utc_clock, job_programs=None, filing=None, graph_edits=None, queue=None)` composes the retained domains with Operations and shared Context. Read the exact current signature in [domain composition](app/qorqut/domains/__init__.py); optional integration arguments evolve there. `paths` is explicit `InstancePaths`, not a projects-root string. The `ProjectDomains` dataclass includes Tasks, Actions, tags, queue, shared Context, neutral items and retained domain services. Stories and the former Requests domain are not members.
`job_programs` is the shared `ProgramRegistry`, not an ad hoc task map.
Missing required programs fail explicitly. No handler starts agent sessions.

Compose `ProjectDomains.resolve_file_target` for resource type
`managed_document_files` with the catalog/profile registered-file resolvers.
Use `PreparedFileExecutor` for allow-mode writes and the same `FileApplier` for
signoffs. Document files and immutable proposal bytes are never rewritten by a
transport serializer. All mutation options require idempotency; existing mutable
records additionally require `expected_revision`.

## Retained domain reference

The source schemas are authoritative. The authored-document and relationship interfaces below are separate from the published Context graph, whose current integration is [documented here](docs/v1.2/CONTEXT_COMPOSITION.md). Retired Context-base details are historical and must not be used to restore removed tools.

## Adapter Results

Results are inside the canonical `OperationResult.data` envelope:

| Domain | Collection | Detail/mutation |
| --- | --- | --- |
| Tasks | `tasks`, `next_cursor` | `task`; config: `config`, `revision`; assignees: `assignees` |
| Activity | `entries`, `next_cursor` | `entry`, including `labels` |
| Tables | `items`, `next_cursor`, `purposes` | `table`; typed rows and purpose-specific view constraints |
| Documents | `items`, `next_cursor` | `document`; mutations also `documents`, `deleted` |
| Assets | `items`, `next_cursor`, `groups` | `asset` or `deleted` |
| Signoffs | `items`, `next_cursor` | `signoff` |
| Relationships | `items`, `next_cursor` | `relationship`; typed endpoints, role, context and timestamps |
| Context items | `items`, `next_cursor` | `item`; graph: `nodes`, `edges` |
| Context reviews | `items`, `next_cursor`, `item_revision` | `item`, `review_ids`; history: `reviews`, `next_cursor` |

Domain `operations.py` input schemas are the executable adapter contract. Request
IDs retain historical string identities; new IDs are UUIDs, except a new Task's id,
which is a short generated code (`qorqut_operations.tasks.identity`, five characters
of `23456789abcdefghjkmnpqrstuvwxyz`) unique across every project and Global, archived
Tasks included. Document/asset IDs
are registered UUIDs, not request-supplied paths. Document views include
`metadata`, `source_refs`, `agent_id`, `body`, `content_hash`, and `file_resource`.

Project Materials additionally expose `material_type`, `origin`, and `tags`.
`context_items_list` filters these across documents;
`context_list` and `context_search` accept the same filters for the text library
(use `tag` for one label). Published content is included. `materials_update`
accepts `material_id`, `changes: {material_type?, tags?}`, and an expected revision.
It edits classification metadata only, never source bytes or permission policy.
Tags replace the whole list. Raw uploads and published content
have fixed types; origin is immutable. Notes retain their dedicated tools; the old plan-file tools were removed.
Asset bytes use the registered file target after scoped authorization. `notes_list`
defaults to the agent's own notes or the human's project notes; `agent_id` selects
same-project teammate reads. Agents may update only their own notes.
Agents no longer create private notes with `notes_create`; existing ones stay readable.

Out-of-band authored edits are readable with `metadata_stale: true`. An update
must then supply the observed `expected_content_hash` as well as its indexed
revision. This acknowledges the exact current bytes without a read-side mutation.
Protected project documents use `context_document_update`; registered global
instructions use `shared_instructions_update`. Topic moves cannot relocate them.
Context mutations regenerate a flat file inventory in `INDEX.md` as a registered
`context_index` within the same exact file plan. The read-only
`document_index_sources` target hashes scoped document revisions, so concurrent
new documents cannot silently make a prepared index stale. Context and request
worker programs include that explicit resource type in their declared bounds.
The inventory is not a hierarchy. Topic membership, parent relationships, people
mentions, Story links, task assignments and blockers all use `relationships`.
Task mutations take `assignee_ids`; the list filter `assignee_id` selects one
assignee's shared queue. Assignment never launches an agent.

`context_review` explicitly acknowledges selected relationship/source versions
for one item. An optional same-item domain edit is atomic and retains its normal
permissions and signoff requirements. Reading and filing never acknowledge
evidence. See [Context Relativity](docs/CONTEXT-RELATIVITY.md) for the shared model,
archive behavior, source fidelity and review semantics.

MCP `context_list`, `context_search` and `context_get` use bounded library
projections, excluding private Notes and raw inbox/transcript files.
Dashboard and worker document reads retain their full projections. Accepted
context-bucket learnings enter the existing filer atomically with owner review;
delta-bucket learnings use `learnings_work_*` state and note operations. See
[learning and context contracts](docs/agent-platform/LEARNING-APPLIER-IMPLEMENTATION.md)
for scope, cursors, recovery, completion targets and preparation.

## Platform Signoffs

The host registers no platform adapter: there are no `signoffs_platform_*` operations and no `platform.dispatch`,
`platform.reconcile` or `platform.cancel` programs. The one channel that used them, ordinary project email (`email.send`), is
retired from core, and the optional Fastmail provider's `fastmail_*` account actions follow the owner-input model instead of
staging a platform Signoff. A stored platform-action Signoff keeps its recorded evidence and execution state, stays readable
through `signoffs_list` / `signoffs_get`, and cannot execute, retry or cancel. Generic Signoffs (internal changes and input
requests) are unchanged. See [Email ownership](docs/EMAIL-OWNERSHIP.md).

Filing operations accept exact frozen outputs and optional
`expected_documents[{document_id,revision,content_hash}]`. The source snapshot
API is `documents.snapshot_for_job(ctx, kind, arguments, uow)`; it returns source,
topic/person rosters, mandatory briefs read-only, and related source documents.
Provider calls run outside UoWs. All job creation uses the shared ProgramRegistry.
The worker atomically revalidates current authority
and persists the dispatch intent before sending. Owner changes check the same
job revision and refuse already-started dispatch, closing the rejection/send race.

## Storage

`projects.config_json` is the sole general project configuration. Indexed
name update atomically; legacy config `id` is not the project UUID.
This is ordinary agent-visible data; secrets belong in provider/connection
configuration, referenced by stable IDs, not in project settings or proposals.
`project_configs.domain` names the domain of an operational setting (for example `tasks`). Document namespaces remain raw project UUIDs
(or `global`), independently of application target namespace `project:<UUID>`.
`data_tables` and `data_rows` hold general tables. Specialized domain tools wrap the same
table mutation, validation and Git-versioning path as the dashboard grid. Purpose fixes the
required columns and domain rules; tags only group tables.

Request creator attribution, installation ownership and job identity/output
bindings are explicit. Dispatch intent and external receipts freeze once
populated. Only the shared schema owner appends numbered migrations; no generic
SQL/file mutation API is exposed.

## Notes Context snapshots

`notes_upload(document_id, expected_content_hash?)` submits a selected project
note using the displayed revision. It creates a `context_upload` with a source
reference and a `context.file` job, and records the upload ID and snapshot hash on
the original note in the same prepared application. Unchanged snapshots cannot be
submitted again; `context_retry` retries failed filing. Changed snapshots create
new linked uploads, preserving prior versions.

The `notes-v1` snapshot is escaped XML-like text: a `<note format="1" title="…">`
contains `<text>`, `<item status="todo|white|in_progress|done|blocked|cancelled">`
and `<divider />` blocks. Bold blocks carry `bold="true"`. The authored body uses
LF between independent blocks and U+2028 for a soft break within a block; export
converts soft breaks to LF inside the enclosing tag. Existing raw LF boundaries
are never guessed to be continuations. Status keys use trimmed display text,
including soft breaks rendered as LF. The filer treats the complete snapshot as
one paragraph unit to preserve all block boundaries and original escaped bytes.

`notes_create.date` optionally assigns an entry date for the activity board.
Journal handlers are retired. Metadata-only catalog entries remain solely so
immutable published roles with old Journal grants can still validate; no Journal
operation is installed or callable. Notes reads retain legacy `journal` records
and explicit updates adopt `project_note` without changing the registered path.

Former Journal entries use `content_format: plain_text` in registered metadata.
The Notes editor treats their whole body as literal free text; Context export
wraps it in one `<text>` block without parsing dashes, dividers or bold tokens.
A metadata-only `notes_update` on a Journal record adopts that format and kind
without changing any source file bytes. Normal subsequent edits preserve the
format and use the regular revision/hash checks.

## Transcript Uploads

`context_upload` accepts an optional `transcript: true`, which marks the body as a
verbatim call or meeting transcript. The upload is stored with the material tag
`transcript`, and its Context source carries `tags: ["transcript"]` (no other tag
is ever sent, so tagging a document later never changes its source). The filer's
general input policy reads a tagged source as a transcript: it records who said what
that matters later, with the speaker named. `context_items_list`, `context_list` and
`context_search` find these uploads with `tag: "transcript"`. The dashboard sends
`transcript` to `POST /api/project/<slug>/context/upload` (and the Global route) from
its Uploads "Transcript" switch.

The earlier call and meeting fields (`origin` `call`/`meeting`, `occurred_on`,
`participants`) are no longer accepted. Uploads made with them keep those values in
their stored metadata, and their sources still carry them unchanged so their digests
do not move.

For every upload, a filing answer that lists one existing Person in two
`people` entries is refused with a diagnostic and gets the usual second attempt, rather
than failing once the plan is built and leaving the upload pending.

## Global Context Upload

`context_upload`, `context_people_list` and `context_people_get` are also usable at
Global (`project_id` `None`), under the existing `read_global_context` capability;
no new capability was added. `context_upload` additionally requires the installation
owner at Global (the `context_retry` pattern), so a teammate or an ecosystem agent
holding `read_global_context` cannot upload there even if their tool policy allows the
operation. `story_ids` is rejected at Global with `validation_error` "Stories are per
project"; an empty list is accepted. Everything above (the transcript tag,
`context_retry`) applies the same way, against Global topics under the projects root
rather than a project's `context`. `context_people_list`/`context_people_get` never
cross the project/Global boundary in either direction.

Global documents are classified like project ones: `classification()` in
`materials.py` admits a row when `project_id` is set or `namespace` is `"global"`, so a
filed Global `context_note` carries `material_type`/`origin`/`tags`, and
`context_list`/`context_search` with `scope: "shared"` and an `origin`/`material_type`/`tag`
filter return Global materials (a project-scope call still never does). The dashboard
sends Global uploads to `POST /api/root/context/upload` and finds Global Persons with
`POST /api/root/context/people`, mirroring the project shapes above; neither is on the
generic `/api/root/operations/` allowlist, since Global context traffic stays on
hand-written compatibility routes.
