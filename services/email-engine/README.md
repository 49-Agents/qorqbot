# Email Engine

Fastmail JMAP project mail service with an optional owner-configured Outlook web
sender and private reply collector for Qorqut. No legacy email repository is
read, imported, or required. This is a service with a send worker, not an agent
plugin. Agent procedures live in the separate email-management and Paper
(email-outreach) repositories; Qorqut owns assignments and approvals.


Qorqbot installs, starts and stops this service itself in every installation (as a child process on a loopback port,
under a fresh administration token each start), and it also runs on its own as before: the live installation keeps using an
external engine for Fastmail through the `qorqut-fastmail` package. **Fastmail is optional.** Without `FASTMAIL_API_TOKEN` the
engine starts with no Fastmail account and every project-mail feature that needs Fastmail (mailboxes, sends, history,
Outlook, integrations, `/fastmail`) answers a fixed `fastmail_not_configured` error. Gmail and Fastmail accounts are handed to the
engine at run time and held in memory only (see [accounts and arrivals](#accounts-and-arrivals)). The ordinary owner-account path
(`/fastmail`, authenticated with the distinct administration token) needs **no project-mailbox registration**:
`EMAIL_MAILBOXES_FILE` may be omitted or an empty array, in which case the project-folder sync loop is idle and `/mailboxes`
lists nothing. Project mailboxes, shared senders and managed Outreach routes remain optional engine features.

```text
Claude agents / owner dashboard
             |
    Qorqut HTTP/MCP + owner review
             |
    durable Qorqut background jobs
             |
    this service on dashboard host
             |
    Fastmail JMAP -> dedicated project folders
```

## Run And Test

Python 3.12 or later:

```sh
python3 -m venv .venv
.venv/bin/pip install -e '.[test]'
.venv/bin/pytest -q
.venv/bin/python -m engine_email
```

The tests use local fixtures and mock HTTP. They do not authenticate Fastmail,
send real mail, or run Claude. Controlled live acceptance is still required.
See [configuration](docs/CONFIGURATION.md) before running the service with credentials.

## Send Guarantees

Only the send credential accepts a fixed outgoing message. The read credential
cannot send; it can cancel a queued, not-yet-started send. Both belong to trusted services, never agents. A request ID can
identify only one exact payload. Sender and project must match the registered
mailbox. Account, project-folder and address bindings cannot be reassigned.

Optional owner-configured shared sender profiles select an external connected
Fastmail identity or the explicitly configured local Outlook browser session,
while retaining the original project mailbox folder. Profiles
can grant selected projects or all current and future registered mailboxes. One
all-project profile may supply the outreach default and shared writing context.
Default selection is drafting metadata; execution retains the exact approved mail.
The approval and durable ledger bind the transport; missing historic transport
means Fastmail. A configuration change cannot reroute an uncertain send. A configured
required footer must already be the exact final nonblank line in approved text.
Profiles remain disabled until their external authenticated sending path passes acceptance.
All configured aliases for an actual external account share an atomic rolling
24-hour allowance (default 250), with an additional installation-wide ceiling of
220 across all shared senders and projects. The lower available allowance wins. Unresolved reservations hold capacity until
reconciled. Queued sends resume in the engine before their exact approval deadline;
Qorqut reads the existing receipt. See
[shared senders](docs/CONFIGURATION.md#optional-features).

The service saves a provider draft's immutable ID, verifies approved recipients,
body and attachments, records its sending intent, then creates one JMAP
EmailSubmission. The creation response is saved immediately: JMAP permits the
provider to remove a completed submission before a later lookup. A saved `final`
receipt remains valid across restarts; pending receipts are reconciled by lookup.
Acceptance alone is not completion. Network uncertainty remains
unconfirmed; it never permits a blind retry. `submission_confirmed` means the
provider has irreversibly relayed the message to at least one recipient. It does
not prove delivery to every recipient's inbox.

One Fastmail account can hold many project addresses. Native address actions
file their mail into dedicated project folders; the engine never guesses
ownership from visible To/From headers. Ambiguous folders are excluded. The
Fastmail token can access the account, so application folder isolation is not a
provider-level permission boundary. Keep the token private to this service.

Provider mail is authoritative. Cached messages, folder cursors and Qorqut's
read-only context can be rebuilt. **The send ledger and mailbox bindings cannot
be discarded.** Back up the database using SQLite's backup API, not a live copy
of just the database file. To rebuild mail, reset saved folders with
`EmailService.reset_sync`; preserve the revision counter, bindings and send ledger.

The opt-in private archive can capture future observed changes across the entire
Fastmail account, including personal and non-project folders. It retains raw MIME,
attachments, provider metadata and folder catalogs in an encrypted SQLite archive
for independent research and data science. Its collection scope does not grant
project inbox access. See the [archive format and limits](docs/HISTORY.md).

## Deliberately Small

One optional Fastmail provider, any number of Gmail and Fastmail accounts, an optional bounded Outlook adapter, one polling
service, one new-mail loop, a durable SQLite ledger and its own reconciliation loop.
The engine wakes no agent: it only records new-mail arrivals (sender, subject and ids, never a body) that Qorqbot reads and
decides what to do with.
No campaign automation, forwarding classifier, generic provider
proxy, webhook infrastructure or plugin execution framework; the account routes hand over and forget credentials only. Body format is plain text; attachments are limited to ten files and
20 MiB combined, and outgoing messages to fifty unique recipients.

Useful later simplifications: remove unused provider wrappers when live testing
identifies them; centralize the few duplicated wire limits only if they drift.
Do not weaken approval snapshots or uncertain-send handling to shorten code.

### Accounts and arrivals

The engine serves several mail accounts through one surface. `GET /accounts` lists them (`account_id`, `kind`, `address`,
`state` of `ready`, `reconnect_required` or `unreachable`). The Fastmail account from the environment appears as
`fastmail` (kind `fastmail`); a Gmail or Fastmail account is put there by Qorqbot with `PUT /accounts/{account_id}` and is
forgotten with `DELETE`. Its credentials stay in engine memory: never in SQLite, a log line, an error text or a response, and Qorqbot hands
them over again after every engine start. `GET|POST /accounts/{account_id}/{path}` is exactly the `/fastmail/{path}` surface bound
to that account; a receipt in the account ledger is served only through its own account's route.

One loop asks every account for inbox mail that arrived since that account's cursor every `EMAIL_ARRIVAL_SECONDS` (default 600,
minimum 60) and records sender, subject and ids in the `arrivals` table. `GET /arrivals?after=<seq>&limit=<1..200>` returns
them oldest first with the highest sequence number issued. A new account's first pass only stores its position. Rows older than
14 days are pruned. Details and the HTTP contract are in [configuration](docs/CONFIGURATION.md#accounts-and-arrivals).

### Managed outreach routes

A trusted core caller can give each project an archive-only mailbox bound to one
shared sender, without a public address or another login. See
[managed outreach routes](docs/INTEGRATION-CONTRACT.md#managed-outreach-routes).

### Managed mailbox registration

The optional `EMAIL_ADMIN_TOKEN` enables `POST /mailboxes/configure` for the
trusted core service. Use a separate random token of at least 32 ASCII characters,
distinct from read/send credentials, in private service environment files only.
Read and send tokens cannot administer routes. Leave it unset to disable this API.

The request contains `request_id`, `expected_revision` (0 for an unmanaged/new
route), and `mailbox` with `ref`, `folder_id`, `project_id`, `address`, `aliases`.
Core supplies the authorized project ID. The address and aliases must already
have valid Fastmail sending identities; the folder must be dedicated and readable.
The API does not create provider accounts, DNS records or send test messages.

Routes and request receipts are stored atomically in the existing SQLite database.
`GET /mailboxes` includes `mailbox_revisions`. Retry an uncertain request with its
original ID and payload; reread revisions before making a different change.
Existing mailbox/folder/address ownership is immutable, including historical
alias bindings. Managed alias settings override static aliases after restart;
conflicting static ownership fails closed. Back up this database along with the
static configuration; managed routes cannot be recovered from the JSON file alone.

Registration resets only the account listing cursor for a normal provider replay.
Existing cached messages, send receipts, history and shared quota reservations
remain intact. Core imports the new route through its ordinary project email
projection. Deploy this engine and core's project email tools together, configure
the same private administration token on both services, then adopt the updated
Ordubashy role. Registration itself does not restart services or agent sessions.

### Project mailbox views and ownership hints

The read-credential `/mailboxes/{mailbox}` surface also serves read-only
provider-side project views: `search`, `drafts` (listing only), and ranged
`attachments`/`attachment` pages mirroring the `/fastmail` semantics
(offset/limit, at most 5 MiB per request). A project owns exactly the mail in
its bound folder; for mail a workflow moved into the account's shared
Drafts/Sent/Trash, the trusted core service passes explicit `owned_ids`
ownership hints. A hint never opens another project's folder or a
private-history folder, and provider-wide totals are withheld from
shared-folder views so foreign counts do not leak. These views never mutate
provider state and do not extend the read credential's write powers: moves,
trash, restore, flag updates and draft creation stay on the admin-token
`/fastmail` account surface with its state pins and protected-folder guards,
with project-scope authorization enforced application-side in core. See
`engine_email/project.py` for the exact contract.

### Owner account mail controls

The separate `EMAIL_ADMIN_TOKEN` also gates the explicit `/fastmail` account
surface used by the owner-authorized Ordubashy capability. It lists the pinned
Fastmail account, folders and sender identities, and supports bounded account
search, message/thread reads and attachment ranges. Account mutations use one
strict action schema and a request ID; the SQLite operation ledger is written
before any provider write and stores completed, failed or uncertain receipts.
Retries replay a saved receipt and never resend an uncertain submission. The
surface does not expose the read/send credentials or arbitrary JMAP calls.
Registered project and private-history folders cannot be renamed or deleted;
ordinary Fastmail aliases and rules remain provider settings.

### Integration envelope for automated cold-outreach callers

An optional `EMAIL_INTEGRATIONS_FILE` registers scoped trusted-service
credentials (e.g. the Paper outreach service) with their own `/integrations/*`
routes: idempotent send-intent submission, lookup, cancellation, and thread
handoff. These credentials cannot use the read/send/admin routes, and legacy
tokens cannot call `/integrations/*`. Submission always queues for the worker
rather than dispatching synchronously, sharing the existing send ledger,
capacity reservations (including the installation-wide 220 ceiling), and
shared-sender caps with direct send clients. A reply correlated to a sent
cold-outreach intent cancels every other still-queued intent for that same
contact before the worker's final send claim; ordinary conversational sends
are never touched. See [the integration contract](docs/INTEGRATION-CONTRACT.md) for
routes, schemas, the receipt state machine, and idempotency/conflict rules.
