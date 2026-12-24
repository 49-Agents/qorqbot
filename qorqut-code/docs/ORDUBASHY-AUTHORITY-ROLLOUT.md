# Ordubashy authority: foundation and pre-effect holds

## Release status

This is a **default-off foundation, not a completed live feature**. Migration
adds empty tables, never synthesizes grants from legacy approvals or replays old
submissions. With no `owner_authority_rollout` row, existing policy and execution
behavior is unchanged. In particular, legacy action cards do **not** gain the
new full-submission safety guarantees merely by installing this release.

No production transactional adapter is installed. The local Task-title canary
described below requires explicit dependency injection by a trusted isolated
host; the shipped runtime has no adapter registration, toggle, or API that
activates it. An existing legacy approval keeps its existing semantics when
rollout is off. No approval or answer is converted into owner authority merely
by upgrading. Prose is not a substitute for enforcement.

## Implemented boundaries

- `Application.authorize` checks governed mutations after ordinary policy, so
  coordinator owner-parity, composed effects and MCP browser/transport bridges
  cannot override a hold. The same guard runs before preparation and stored-plan
  validation, including approved Signoff/file execution.
- `Application.apply_prepared` admits an exact local record plan and finalizes its
  receipt in the same SQLite write transaction. A typed, trusted
  `TransactionalAdapter` is necessary but not sufficient: one current owner
  grant must bind the exact manifest and authenticated worker claim. Production
  assembly does not register an adapter. File, job, compound, platform and
  external descriptors cannot be enabled by a record-only adapter.
- When rollout is enabled, `BackgroundService.run_one` quarantines **all**
  queued/recovering programs before worker, definition and cancellation checks,
  provider execution or system outputs. Attribution to an owner, watcher or
  learning-applier does not exempt a job. Existing state (including
  `cancel_requested`), dispatch intent, receipts and retry identity survive.
  It records a blocker and defers a recheck for an hour, without creating a new job.
- A server-side scope revision orders stops and admissions, independent of
  timestamp or event delivery order. Stop-before-admit blocks dispatch;
  stop-after-admit preserves in-flight/unknown and refuses stale finalization.
  External rollback is never promised.
- An effect can be admitted once. Lost receipt/timeout remains unknown; repeated
  admission is refused, not interpreted as new permission. Grant IDs and effect
  IDs reject rebinding. Manifest hashing uses canonical JSON and actual prepared
  changes/preconditions, not only reference strings.
- Executor/profile, session registration, delegated assignment/binding and
  generation are bound. Application reuses existing live principal and delegated
  lease authorization. The ledger independently rechecks active executor profile
  revision; future provider adapters must perform the same current-context and
  live binding check before calling ledger APIs.
- Direct authenticated owner and ordinary read routes remain available.
  Non-job learning-applier/watcher agent routes are unchanged. System
  mutations are governed regardless of the job initiator; trusted attribution
  alone does not authorize output application.

## Authority APIs and deliberate limitations

`AuthorityLedger.enable`, `revise_scope`, and `grant` are trusted host APIs,
not exposed agent operations. They verify the active installation owner from
storage. An explicit direct-owner instruction can be bound to an exact plan;
a manager, worker, machine interpretation, blank response or card state cannot
mint a grant. `revise_scope` must run at the authenticated input boundary,
before acknowledging a scoped stop. A later new instruction advances the
revision and can release only its named scope.

### Isolated local canary

The injectable `TaskTitleAdapter` supports exactly one title-only update of an
existing Global Task from a current non-delegated Global agent in the governed
lane. The regular Task operation prepares the record mutation; the Signoff
service forces review even if ordinary policy allows it. The staged proposal
pins the namespace, Task title scope, scope revision, exact plan hash and
executor profile. Execution uses the trusted Signoff worker, not an agent
terminal or a delegated assignment.

Only an authenticated owner's exact, bare **Approve** decision on that proposal
can grant it. The immutable canonical submission, scope revision, grant and
durable apply receipt are linked in one transaction. The grant binds the exact
Signoff ID, proposal revision, payload hash and prepared manifest. A cached or
lookalike card cannot authorize another effect. The worker revalidates policy,
scope, owner and executor before updating the Task and issuing its effect
receipt in the same write transaction.

A rejection or approval with nonblank feedback holds the scope without creating
an apply receipt. The full input is retained; its text is not interpreted as
authorization. Validly addressed owner input is retained even if a changed
Task or authority makes the reviewed effect stale. A self-authored owner
message in the private conversation on a verified canary Signoff, including
one superseded by a replacement, also holds **only the original Task-title
scope**. The hold commits atomically with the private message; no shared note,
canonical-envelope copy, or private body is emitted by the authority hook. The server records the private message
ID in the internal hold ledger, even if an isolated host restarts without the
adapter. A previously staged proposal cannot clear a newer hold; an exact, fresh proposal and authenticated bare approval are
required. Once the local transaction commits, a later hold does not undo it.

### Not implemented or safe to enable

No resolver interprets free text, replies, question-card selections, structured
conditions, or compound instructions into grants. Unknown or unsupported
governed mutations are not admitted. Full-text clarification and durable
clause handling remain separate from this positive allowlist. The enabled
isolated lane does not allow agent submission claim/track/finish mutations,
so it is not end-to-end follow-up handling. Task discussions, other channels
and general instructions do not currently create these exact title-scope
holds; only the verified canary Signoff decision and private thread do.
No provider
adapters for sends, publishing, spend, disclosure, file mutations, network calls,
or autonomous background work are installed. Each would need an exact
manifest, stable effect/provider IDs, current authorization and verified
reconciliation before any retry of unknown effects.

There is no live provider dispatch implementation yet. The generic
ledger is not permission to bypass these adapter requirements. Raw execution
outside registered Operations routes is outside the implemented boundary.
Native full-access launch, direct HTTP/browser access, extensions, and nominal
reads with external side effects need verified process/OS, network and identity
isolation before any live activation. This adapter is not that isolation. A legacy plan `signoff`
check remains a response checkpoint, not an owner-effect authorization. In an
enabled lane confirm/skip and plan changes are held without an adapter; existing
management behavior is not removed globally.

## Activation, migration and rollback

Apply `ordubashy_authority` through the normal **offline** upgrade chain after
stopping/draining all services and workers. The exact frozen schema fingerprint
rejects older workers against the upgraded store. Never enable during an in-flight
legacy provider call. Review queued work and reconcile any existing dispatch
intent before restart; do not drop or blindly replay it.

Only a trusted owner-authenticated host route may enable `hold` or `enforce`.
Neither mode has a permissive fallback. Enabling now would hold all governed
mutations because production registers no adapters. Only the isolated fixture
injects this local adapter; production activation is not part of this change. The rollout is persistent, not an environment toggle.
Rollback refuses to remove ANY populated authority ledger even with
`--discard-rows`. Retain authorization and quarantine affected work for incident
response. Empty migration rollback is supported.

## Validation

`python -m unittest test_ordubashy_title_adapter test_ordubashy_authority
test_private_signoff_delivery_recovery -v` under the application test PYTHONPATH
runs real SQLite, Task, owner decision and Signoff worker entry points, and
covers default-off compatibility, closed production inventory, exact proof,
duplicates, stale proposals, refusal, and private scoped stops.
The separate foundation tests use fake operations/providers:
exact grant and receipt replay, no owner grant from manager/interpretation,
changed bytes/session, scoped stops before/after admission, concurrent admission,
unknown-effect no retry, unsupported external/file/job gates, stored Signoff
validation, pre-validation provider quarantine, system output fencing, owner/read compatibility,
and authorization-preserving rollback. These are not live provider tests.
