# Outlook mailbox watchdog

This is the existing standalone watchdog (baseline `ac190295418a362a0e32f6ff31685e63f0b2c91b`),
now maintained beside the email engine. It inspects the actual Outlook mailbox,
not just Chrome's process or `/health/live`.
The named sender tab takes precedence over unrelated broken tabs; page checks
run concurrently under bounded deadlines. A failing named sender remains unhealthy.

## Detection and recovery

- The timer runs 30 seconds after each completed check. The read-only probe has
  a 17-second outer deadline and never takes the sender lock. Two failed samples
  within two minutes qualify for recovery (normally about a minute; at most
  roughly 95 seconds to the second result with normal timer scheduling).
- Only a restart takes the engine's existing `.outlook.lock`. The watchdog waits
  at most eight seconds each tick, then records `recovery_wait`. After two minutes
  of waiting it reports `needs_attention` and raises an urgent notification.
  Detection continues throughout. It never interrupts an in-flight send.
- After obtaining the lock, probe again before restarting. Restart only the
  dedicated Outlook browser and verify while retaining the lock. Preserve the
  30-minute cooldown and failed-recovery latch. Login/configuration errors need
  attention, not repeated restarts. A healthy probe clears the latch.
- Failed recovery, login/configuration problems and cooldown-blocked recovery
  raise one incident: a message to Ordubashy, sent through the local Qorqbot
  service, when it fires and one when it resolves.
  A repeat while the incident stays firing sends nothing. An unsuccessful call is
  retried next tick with the same idempotency key, so a lost answer never delivers
  a message twice. The service's acceptance is recorded as `queued`, not proof
  that Ordubashy has read the message. No email is used to alert about email failure.
- Intentionally inactive engine/browser services are left inactive. No ledger
  writes, approval extensions, test emails, or retries of uncertain sends occur.

## Health and Paper/integration reads

`state.json` remains private (0600). The same directory contains a credential-free
`health.json` (0644), so the directory must be traversable (0755). The public
snapshot contains only account reference, status, timestamp, reason, recovery
state and notification status. It contains no mailbox address, tokens or mail.

Set `EMAIL_OUTLOOK_HEALTH_FILE=/var/lib/qorqut-outlook-watchdog/health.json` in the
email-engine service environment when deploying the corresponding engine change.
The engine treats missing, malformed, wrong-account, future-dated or older-than-
two-minute snapshots as `unknown`; these never produce `send_available=true`.
A known provider failure also takes precedence over a healthy UI sample until
a successful bridge operation clears it.
Unconfigured installations retain their existing behavior.

The existing `/mailboxes` shared-sender metadata adds `health` and uses it for
`send_available`. Scoped `/integrations/routes` responses add `sender_health`
and `send_available`. Consumers should report “Outlook unavailable; emails queued”
for unavailable health, and “Outlook health unknown” for stale/missing health.
A durable route's `ready`, revision, generation and blocker are unchanged: route
provisioning is separate from live sender health. This avoids invalidating
campaign pins or revoking approvals because of a transient tab crash. These
fields expose the information to Paper/agents; they do not alter Paper's stored
campaign lifecycle or claim that handoff means delivery. `/health/live` remains
process liveness only.

## Installation

Prepare and review a committed release first; do not point root systemd services
at a writable worktree. Install the scripts into a root-owned immutable directory,
render `@INSTALL_DIR@` in the service, and install both units. Retain the existing
state and cooldown. This service is independent of the host app's native sessions.

The alert needs no key. The local Qorqbot service treats a request that names one
of its configured service origins as `Host` and `Origin` as coming from the
installation owner, so the message arrives from the owner. The private file
`/etc/qorqut-email/outlook-watchdog-notify.json` holds the service origin and the
agent id of the installation's Ordubashy (the `agents_message_recipients`
operation lists the agent ids):

```json
{
  "qorqbot_url": "http://127.0.0.1:1049",
  "ordubashy_agent_id": "00000000-0000-4000-8000-000000000000"
}
```

These are example values, not a supplied configuration. `qorqbot_url` is a
bare origin (scheme, host and port, no path) that the service lists among its
configured origins; the watchdog follows no redirect and uses no proxy. The
unit keeps its network access: do not add `PrivateNetwork=` or an address
restriction that blocks the service's address.
A missing, unreachable or refusing service is recorded as `notification_status=failed`,
never as a delivered alert. Use `--check-notifications` to verify the path without
posting an alert: it asks the service for its recipients and succeeds only when the
service answers and the configured agent is among them; otherwise it prints
`configuration_error` and exits with status 1. Verify that Ordubashy receives the
message before treating alerting as operational; do not manufacture an outage on
the live sender to test it.

After installing, reload systemd and restart the watchdog timer (not Chrome or
Paper). Run the hardened watchdog once, confirm the fresh health snapshot is
readable as the engine user, check sender metadata, and verify the message path.
An attention state or failed notification exits nonzero for systemd visibility.
A healthy sender with `notification: failed` means alert delivery needs repair;
it does not mean Outlook itself crashed.
`--check-only` probes without acquiring the sender lock, saving state, restarting
or notifying. Disable using `systemctl disable --now qorqut-outlook-watchdog.timer`.

## Verification

Run from the repository root in an environment with the email-engine dependencies:

```sh
python3 services/email-engine/tools/outlook_watchdog/test_watchdog.py
node --test services/email-engine/tools/outlook_watchdog/test_probe.mjs
PYTHONPATH=services/email-engine python3 -X pycache_prefix=~/.cache/qorqut-tests/pycache -m unittest discover -s services/email-engine/tests
```

These checks are not part of the repository test runner's suites; the compile-cache
prefix is the shared one described in
[Running tests](../../../../qorqut-code/README.md#running-tests).

Checks use synthetic tabs, real temporary flock files, a loopback stand-in for
the service, and temporary health snapshots. They cover an unresponsive/crashed renderer,
login-required state, busy-sender detection and restart fencing, failed recovery,
notification retry/deduplication/recovery against a stand-in for the service, stale
health, and unchanged route pins. They do not send production messages or restart
live services.
