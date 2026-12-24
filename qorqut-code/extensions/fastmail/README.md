# Fastmail

A Qorqbot extension for [Fastmail](https://www.fastmail.com). Ordubashy reads and tidies the owner's Fastmail mail through one
API token the owner makes in Fastmail, works with their Fastmail calendar, and sends an email only after the owner has approved
exactly that email.

The extension follows the [extension contract](../../docs/EXTENSION-CONTRACT.md). It is one built-in folder:

```
extension.yaml
plugin/skills/fastmail/SKILL.md
plugin/instructions/setup.md
code/pyproject.toml
code/qorqut_fastmail/
docs/
```

Qorqbot finds it at start, draws its card in Settings, Connections, and supplies the set-up tool, the private folder and the
switch for each agent. It needs the built-in email engine's package (`requires.extensions`). The factory, the load and `install`
read no token, contact nobody and take no configuration. A download carries the folder and builds no wheel for it.

- The twenty `fastmail_*` tools (eight reads and twelve changes, see [docs/OPERATIONS.md](docs/OPERATIONS.md)) are Global, need the
  `manage_fastmail` grant and are for the configured Ordubashy and a registered global worker. Per-agent restrictions (a read-only
  agent) are the agent's own tool settings.
- Every send, reply and forward (`fastmail_send`, `fastmail_reply`, `fastmail_forward`) waits for the owner's Signoff on the exact
  message. The owner may change only the subject and the body there.
- Mail goes through the built-in email engine, which holds the account like a Gmail account and notes new mail in its own arrival
  list. The extension has no arrival source of its own.
- The `fastmail` CalDAV connection type for the generic `calendar_*` operations keeps its login in the owner's `calendar.json`
  (see [docs/CALENDAR.md](docs/CALENDAR.md)); it needs no engine and is offered while the extension is ready.
- A source of contact times (`runtime.contact_times`): for an email address it is asked about, the time of the newest mail that
  address sent, or that the owner's account sent to it (To, Cc or Bcc). Drafts, trash, spam and mail to more than 20 recipients
  do not count. Only the time leaves the extension, no message body is read and nothing about an address is logged.

## Connecting

The owner makes an API token in Fastmail (Settings, Privacy & Security, Integrations) that allows mail and email submission and
is not read-only, and gives it to Ordubashy, who hands it in with `extensions_setup` (the guide `plugin/instructions/setup.md`
comes with its `status` and `start`); the owner can also type it on the card. Qorqbot checks it with Fastmail's JMAP session
before anything is saved: a token Fastmail refuses, a read-only one or one without sending is not saved, and a connection that was
ready stays exactly as it was. Accepting the token also makes the program's background worker, gives the configured Ordubashy
`manage_fastmail` and hands the account to the engine.

## What it stores

Fastmail's private folder, `private/extensions/fastmail/` of the instance (folders 0700, files 0600):

- `setup.json` holds the API token exactly as it was typed or handed in. It is read only to hand the account to the engine and is
  never returned to the dashboard or an agent.
- `connection.json` holds what is not secret: the address and the JMAP account Fastmail named when the token was checked.
- `external-engine.json` (optional) names an email engine run on its own, `{"engine_url": ..., "admin_token_file": ...}`, for Paper's
  managed sender routes only; the carry-over writes it from an old selection entry. Mail tools never use it.
- `switch-on.json` (a marker the carry-over leaves, used up at the next start).

Disconnecting takes the account out of the engine, takes `manage_fastmail` back from Ordubashy, sets the program's worker inactive
and removes the two files. The token stays valid at Fastmail until the owner deletes it there.

The extension owns no database table and adds nothing to the host's schema or history. The retired per-Project mail records are
described and exported offline by `qorqut_fastmail.legacy` / `qorqut_fastmail.export` ([docs/LEGACY-MAIL.md](docs/LEGACY-MAIL.md)).

## Older installations

An installation made before Fastmail came under the contract named `qorqut_fastmail.extension:create` in `config/extensions.json`
with the address and token file of an email engine run on its own. Nothing secret can be carried over (the Fastmail token lived in
that engine), so Fastmail starts not set up and Ordubashy asks for a token. The carry-over takes the old entry out, writes
`external-engine.json` from it, and leaves a marker so the agents that held `manage_fastmail` are switched on for Fastmail by name
once it is set up. The program `fastmail.account_mutation` keeps its definition, so a send approved before is completed once; its
account is named by the engine's own id, and a job that names the JMAP account id means the account connected now. A send that was
already dispatched to the other engine can only be recovered from that engine's ledger, which this extension no longer reads: it
ends as unconfirmed for the owner to inspect, never as a guess.

## The instruction layer

An instruction layer made while Fastmail was selected records it as a source (`imported-fastmail-metadata`) and keeps that selection
over an update. The layer reads `qorqut_fastmail/resources/index.json`, `extension.py` and `operations.py` from the `code/` folder of
this folder in the host component of an export (or from the separate component an older export carried), and finds the provider guide,
whose text is in the instruction resources. `guidance()` in `extension.py` is the call the layer proves as the guide's source site;
nothing else uses it, because the plugin skill carries the same guidance. Do not remove or rename these files while an installation may
record Fastmail.

## What it sends to Fastmail

Only the JMAP session address (`https://api.fastmail.com/jmap/session`) with the token, once, when the token is checked. Everything
else goes to the built-in engine on this computer, which talks to Fastmail with the account it was handed. Redirects are never
followed. The CalDAV adapter talks to `https://caldav.fastmail.com` with the owner's calendar login.

## Licence files

`LICENSE`, `LICENSES/` and `RELEASE-LICENSES.json` sit at the top of the folder, as the contract's folder shape has them.
