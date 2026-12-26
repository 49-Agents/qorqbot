# Optional email engine configuration

This service supplies the Fastmail extension's account API, the Gmail accounts Qorqbot hands over, the new-mail records and the
private integration APIs. Qorqbot starts it in every installation as a child process and supplies these settings itself; an
installation that keeps using an external engine for Fastmail (the live one) configures it by hand as below. The removed Fleet
launcher and persona lease module are not required.

Run `python -m engine_email` with a private environment containing these settings. No provider credentials belong in source,
source exports or distributable packages. The administration, read and send tokens must be distinct and at least 32 ASCII characters.

| Setting | Purpose |
| --- | --- |
| `FASTMAIL_API_TOKEN` | JMAP account credential held only by the engine. **Optional**: without it the engine starts with no Fastmail account and project-mail routes answer `fastmail_not_configured`. |
| `FASTMAIL_ACCOUNT_ID` | Optional account selection; otherwise the primary account is selected and pinned. |
| `EMAIL_DATABASE` | Absolute path of the durable SQLite ledger. |
| `EMAIL_READ_TOKEN`, `EMAIL_SEND_TOKEN` | Separate trusted client credentials. |
| `EMAIL_ADMIN_TOKEN` | Required by the optional Fastmail extension's account API; separate from read/send credentials. |
| `EMAIL_HOST`, `EMAIL_PORT` | Listen address and port; use a private local binding. |
| `EMAIL_SYNC_SECONDS` | Poll interval, default 120 seconds, minimum 30. |
| `EMAIL_ARRIVAL_SECONDS` | Interval of the new-mail pass over every connected account, default 600 seconds, minimum 60. |

`EMAIL_READ_TOKEN`, `EMAIL_SEND_TOKEN` and `EMAIL_DATABASE` stay required even without Fastmail (the read and send tokens guard
the project-mail routes). `EMAIL_ADMIN_TOKEN` is required to use `/accounts`, `/fastmail` and `/arrivals`. Only one engine may
run per database file: a second start fails on the lock file `<EMAIL_DATABASE>.lock` (`fcntl.flock` on Unix,
`msvcrt.locking` on Windows). The Outlook transport is Unix-only and is loaded only when `EMAIL_OUTLOOK_WEB_FILE` is set; the
engine starts on Windows without it.

Leave `EMAIL_MAILBOXES_FILE` unset for account-only use. There are then no registered project mailboxes, the project-folder
sync loop is idle and `/mailboxes` is empty; `/fastmail` still serves the owner account through the administration credential.
The Fastmail extension receives the explicit engine URL and the path of its administration token file.

## Accounts and arrivals

All routes below need the administration token as `Authorization: Bearer <token>` (never a query parameter), exactly like
`/fastmail`. Errors are fixed words, never request data.

| Route | Meaning |
| --- | --- |
| `GET /accounts` | `{"accounts": [{"account_id", "kind": "fastmail"\|"gmail", "address", "state": "ready"\|"reconnect_required"\|"unreachable"}]}`. The Fastmail account, when configured, is listed first as `fastmail`. |
| `PUT /accounts/{account_id}` | Body `{"kind": "gmail", "address", "client_id", "client_secret", "refresh_token"}` or `{"kind": "fastmail", "account_id", "api_token", "jmap_account_id"?}` (`account_id` must be the route's id; `api_token` is a Fastmail JMAP bearer token; `jmap_account_id` picks a JMAP account, default the login's primary mail account); answers the public record. Idempotent: the same values change nothing, different values replace the account. Credentials are kept in memory only. `400 invalid_account` (never quotes the body), `409 account_id_reserved` (`fastmail` and the pinned Fastmail account id), `413`, `501 gmail_not_available` when the Gmail provider module is missing. A new account's starting position is taken at once so mail that arrives before the next pass is still noted. |
| `DELETE /accounts/{account_id}` | `{"removed": true\|false}`; also forgets that account's arrival cursor. The Fastmail account of the environment cannot be removed (`409`). Arrival rows already recorded stay until the 14-day prune. |
| `GET\|POST /accounts/{account_id}[/{path}]` | Exactly the `/fastmail/{path}` surface (metadata, folders, identities, messages, threads, attachments, `actions`), served by an account service bound to that account. `404 account_not_found` for an unknown id. The Fastmail account of the environment answers to `fastmail` and to its pinned JMAP account id. `messages?correspondent=<address>` lists the mail that address sent and the mail this account sent with it in To, Cc or Bcc, newest first, without drafts, trash and spam; `messages/{id}?body=false` answers the message without its body and attachments. |
| `GET /arrivals?after=<seq>&limit=<1..200>` | `{"items": [{"seq", "account_id", "kind", "address", "message_id", "thread_id", "sender", "subject", "received_at"}], "latest"}`, oldest first; `latest` is the highest sequence number ever issued (0 if none) and never moves backwards. Defaults `after=0`, `limit=100`; anything else is `400 invalid_request`. |
| `/fastmail`, `/fastmail/{path}` | Unchanged: the Fastmail account from the environment, or `409 fastmail_not_configured` when there is none. |

**Account ids.** Qorqbot names a Gmail account `g` plus the first 16 hex characters of the SHA-256 of its lower-cased address. The
engine takes the id as given (letters, digits, `_`, `-`, at most 255) and does not recompute it. A Fastmail account handed over
with `PUT` is named by the id its caller gives it, and the engine speaks that id: `GET /accounts/{account_id}` names the account
by it, an action must carry it as its `account_id`, and the JMAP account id stays inside the provider (an action that carries the
JMAP id is refused with `409 account_identity_mismatch`). The Fastmail account of the environment keeps naming itself by its JMAP
account id.

**Fastmail accounts.** Besides the one configured by `FASTMAIL_API_TOKEN` (`FASTMAIL_ACCOUNT_ID`), any number of Fastmail
accounts can be handed over like Gmail accounts, each with its own token, held in memory only and never shown in a response, log
line, error text or `repr`. Each is served under `/accounts/{account_id}/...` exactly like a Gmail account, and its new mail joins
`GET /arrivals` with its `account_id` and its login address. The environment route stays as it was.

**Receipts.** Every ledger row freezes the account id inside its action (the registry id of a handed-over account). A route serves, reconciles and replays only rows of its
own account; for another account's request id it answers as if the row did not exist (`404 operation_not_found`) or, when posting,
`409 account_request_conflict`. The legacy `/fastmail` route likewise cannot see a Gmail account's receipts; rows written before
accounts carried an id are still served there.

**Arrivals.** One loop, every `EMAIL_ARRIVAL_SECONDS`, calls each account provider's `account_arrivals(cursor)`:
`{"cursor", "items": [{"message_id", "thread_id", "sender", "subject", "received_at"}]}`. `cursor=None` means start from now and
returns the position with no items; the engine stores each account's cursor in SQLite (a cursor is not a secret) in the same
transaction as that pass's items, so a crash neither loses nor repeats a note. Rows are unique per account and message id and
are pruned after 14 days. A failing account is skipped, its `state` set (`reconnect_required` for a refused credential, HTTP 401,
otherwise `unreachable`), and it recovers on its own; it never stops the loop or another account. Fastmail's provider uses JMAP
`Email/changes` from its Email state and reports only newly *created* inbox messages that are not drafts, not filed in Sent and
not from one of the account's own identities (wildcard identities are ignored); it requests no body or preview. A state the server
can no longer use restarts from the current state.

## Optional features

These settings name private JSON files. Their schemas live in `engine_email.models`; none is enabled by installation.

- `EMAIL_MAILBOXES_FILE`: registered project mailbox mappings. Existing account/folder/address ownership cannot be reassigned.
- `EMAIL_SHARED_SENDERS_FILE`: shared sender profiles, disabled until explicitly enabled. Exact approved transport, recipients,
  footer and expiry remain binding. Shared accounts use atomic rolling limits and a separate installation-wide ceiling
  of 220 messages per rolling 24 hours. The lower allowance wins: a profile still configured with `rolling_limit: 150`
  remains limited to 150 until its owner raises that setting. Campaign-specific Paper limits remain independent.
- `EMAIL_HISTORY_FILE`: encrypted private history configuration, including archive database and key file locations. See
  [history](HISTORY.md) for its format, scope and recovery limits. Enabling account-wide history does not grant other agents access.
- `EMAIL_OUTLOOK_WEB_FILE`: optional Outlook browser transport settings; requires an independently configured authenticated session.
- `EMAIL_INTEGRATIONS_FILE`: scoped trusted integration clients. See the [integration contract](INTEGRATION-CONTRACT.md).

The optional Outlook bridge requires the pinned `playwright-core` dependency beside its own bridge file and a supported Node
runtime. `python -m engine_email.outlook_dependencies check --bridge <bridge-file> --require` checks these dependencies offline,
without opening a browser or contacting a provider. Missing or unloadable dependencies produce specific readiness errors and
never switch to a different sender. The opt-in `stage` subcommand prepares dependencies in a new directory for a separate build;
it does not change or start an installed service.

## Receipt and recovery contract

Keep request IDs and the send ledger. A provider-accepted submission awaiting archive reconciliation is not permission to send
again. Reconcile the same request; never reset its ledger or manufacture a replacement ID. Existing historical payload hashes,
mailbox bindings and transport choices remain unchanged. Back up SQLite with its backup API, including the separate engine ledger.

### Draft edits and unrelated incoming mail

Draft replacement advances the caller's Email state only after a bounded
`Email/changes` read proves the selected draft was not created, updated or
destroyed since that state. It checks again immediately before importing the
replacement and deleting the old draft. A definite method-level `stateMismatch`
can repeat that conditional write once; uncertain writes are never repeated.
Missing change history or an incomplete delta refuses the edit. This preserves
concurrent-edit protection without making unrelated incoming messages block it.
The account read/update API and request IDs are unchanged. JMAP email bodies are
immutable, so the existing replacement-draft ID is returned; callers must adopt
that ID and inspect `old_draft_retained` before further editing.
See RFC 8620 section 5.2 and RFC 8621 section 4.8.
