# Google

A Qorqbot extension for the owner's own Google: Gmail, read and sent through the built-in email engine, and Google Calendar,
through the key the owner's Ordubashy sets up once. The owner approves one card and signs in to Google themself in the live
browser view; nobody types a password. Every send, reply and forward waits for the owner's Signoff.

The extension follows the [extension contract](../../docs/EXTENSION-CONTRACT.md). It is one built-in folder:

```
extension.yaml
plugin/skills/google/SKILL.md
plugin/instructions/setup.md
code/pyproject.toml
code/qorqut_google/
docs/CALENDAR.md
```

Qorqbot finds it at start and draws its card in Settings, Connections. The factory, the load and `install` read no key, start
nothing and contact nothing. An installation made before the contract is carried over by `qorqut.bootstrap.google_carry_over`:
its old selection entries leave `config/extensions.json`, and the key, a pending connect or an unused approval stay in the
private folder where they always were.

## Set-up

Set-up kind `sign-in`: the owner's step is the sign-in to Google, made by Ordubashy with the owner's help, so the card shows
the guide's first paragraph and the status. The two set-up tools are named in the manifest's `setup.tools`, so Ordubashy has them
from the start, in every status, unless he was switched off for Google; the Gmail tools come once Google is `ready`. Ordubashy calls `google_setup_start` once; the owner approves the card, and
`apply` records the approval. He then makes the Google app in the agent browser (nothing in the repository drives that) and
calls `google_setup` with action `connect`, the Desktop client's id and its secret. Qorqbot answers with Google's consent
address, which opens in the agent browser. Google returns to a one-shot page on `127.0.0.1` that exists only for that attempt
(PKCE, a random `state`, no other path served), and Qorqbot finishes by itself. `google_setup` `finish` takes the full returned
address when the browser could not reach that page.

The status the card shows comes from the files in the extension's private folder alone: `ready` when `connection.json` is
valid, `setting_up` while an approval or an unexpired connect is there, `needs_attention` when a file is broken, `not_set_up`
otherwise. `google_setup status` also asks the email engine whether Google still accepts the key.

## What is in the private folder

`private/extensions/google/`, mode 0700 and files 0600:

- `connection.json`: address, client id, client secret, refresh key, the two scopes granted (`gmail.modify`, `calendar`; never
  Drive) and the Ordubashy it belongs to. It is saved before anything else happens, so the one-time code is never lost.
- `pending.json`: a connect in progress. `approval.json`: the owner's one approval, unused until a connection is saved.
- `calendar-only.json`: exactly `{"format": 1}`. It makes Google ready for an installation that only has an own-client Google
  Calendar entry in `calendar.json` (see [docs/CALENDAR.md](docs/CALENDAR.md)), with no Gmail account and no Gmail tool.

## What it gives Qorqbot

- Nineteen tools: `google_setup_start`, `google_setup` and seventeen `google_gmail_*` tools. They were `gmail_*`; an older name
  still reaches its tool where it is stored (`qorqut/retired_operations.py`).
- The Gmail accounts for the email engine (`mail_accounts()`; several can be connected, each with its own Google app) and the `google` calendar provider (`calendar_providers()`),
  both counted only while Google is ready; the Signoff card script, the Signoff visibility and outcome rules, the policy rules
  that keep a send held, the capability `manage_gmail` and the error statuses.
- One durable program, `gmail.account_mutation`, that posts each change to the email engine once.
- A source of contact times (`runtime.contact_times`): for an email address it is asked about, the time of the newest mail that
  address sent, or that the owner's account sent to it (To, Cc or Bcc). Drafts, trash, spam and mail to more than 20 recipients
  do not count. Only the time leaves the extension, no message body is read and nothing about an address is logged.

After set-up the bound Ordubashy gets `manage_gmail` and `manage_calendar` and his session is restarted once with a short
notice. Disconnecting removes the account from the engine, revokes the key at Google (best effort), deletes the private files,
takes `manage_gmail` back from his profile and sets the program's worker inactive. Historical Signoffs and receipts stay.

## Tests

The tests use `httpx.MockTransport`, fake engines and a real loopback listener on `127.0.0.1`; none contacts Google. They are in
`qorqut-code/app/tests/` (`test_google_*.py`, `test_retired_operations.py`).
