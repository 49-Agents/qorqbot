# Google connection

This package supplies the owner's own Google connection: Gmail reading and sending through the built-in email engine, and the key Calendar will use later. It is built into every Qorqbot download. The launcher selects `qorqut_google.extension:create` for new installations and adopts it once, offline, for existing ones. It stays dormant: nothing contacts Google and nothing is saved until the owner asks Ordubashy to connect Google. No terminal step is needed. Core works without the package.

## Set-up

Ordubashy makes the owner's own Google app in the agent browser. The owner approves once on one Signoff card (`google_setup_start`) and signs in to Google themself in the live browser view; no one types a password. Ordubashy then calls `google_setup` with the Desktop client's id and secret. Qorqbot answers with Google's consent address, which opens in the agent browser. Google returns to a one-shot page on `127.0.0.1` that exists only for that attempt (PKCE, a random `state`, no other path served), and Qorqbot finishes by itself. `google_setup` `finish` takes the full returned address when the browser could not reach that page.

The key is one private file in the instance (`extensions/google/`, mode 0600): address, client id, client secret, refresh key, the two scopes granted (`gmail.modify`, `calendar`; never Drive) and the Ordubashy it belongs to. The key is saved before anything else happens, so the one-time code is never lost. The email engine is then handed the account (`Extension.mail_accounts()`, again after every engine start), the owner's Ordubashy is granted `manage_gmail` and `manage_calendar`, and that agent is restarted once with a short notice.

## What is where

- `qorqut_google/setup.py` is the lifecycle (`status`, `approve`, `connect`, `finish`, `disconnect`, `repair`) and the two tools.
- `qorqut_google/oauth.py` is the only code that talks to Google (consent address, code exchange, profile, revoke). Google's answers become fixed sentences; a Google message is never quoted.
- `qorqut_google/store.py` is the private key, the pending attempt and the approval record. No value appears in an error.
- `qorqut_google/listener.py` is the one-shot loopback page; `routes.py` the owner's Connections card (state, disconnect; owner session only).
- `qorqut_google/gmail/` holds the Gmail tools. Every send, reply and forward waits for the owner's Signoff and cannot be bypassed by a policy override.

## Disconnecting

Settings > Connections > Google > Disconnect, or `google_setup` `disconnect`. This removes the account from the engine, revokes the key at Google (best effort) and deletes the private file. Historical Signoffs and receipts stay.

## Tests

The tests use `httpx.MockTransport`, fake engines and a real loopback listener on `127.0.0.1`; none contacts Google. Run, for example, `python -m unittest app.tests.test_google_setup app.tests.test_google_extension` from `qorqut-code` with `qorqut-code/extensions/google` on `PYTHONPATH`.
