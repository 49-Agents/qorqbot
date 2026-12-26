# Release 2.0.0

Published on December 26, 2026 as a
[GitHub release](https://github.com/49-Agents/qorqbot/releases/tag/v2.0.0).
The limits below describe that download; publication does not qualify additional
platforms.

## Contents and source

The release is built from one exact commit of this repository, which
`SOURCE-MANIFEST.json` records, with the runbook's export, projection, audit,
build and check steps. Targets: Ubuntu 24.04 x86-64 TAR.GZ, Windows ZIP wrapping
that exact Linux archive for WSL2 Ubuntu 24.04, and Apple silicon macOS 14+
TAR.GZ and DMG. The built-in WhatsApp helper's corresponding-source archive for
each platform is published beside the download of that platform.

Qorqbot asks the owner to sign in once per installation with an emailed code; see
[the account notes](../ACCOUNT.md). The application is licensed under the PolyForm
Noncommercial License 1.0.0, with a per-person commercial license that is free
until 2027-01-01; see [the license scope](../../LICENSE-SCOPE.md).

## Changes since 1.7.0

[The change log](../../../CHANGELOG.md) has every change with its pull request.
The main ones:

- Updates: from this version on, Qorqbot updates itself from the dashboard and
  carries your data forward.
- Backup and restore: `./qorqbot backup` and `./qorqbot restore`, and nightly
  backups that can go to another disk.
- Sessions: Ordubashy starts a session for each job. They replace permanent
  workers and need no Signoff of their own. One scheduler runs everything that
  repeats, and a Watcher looks for dropped work.
- Signoffs: every kind has its own short list and icon, with Approve on the row,
  "Later" and "Ask tomorrow". Drafts have Approve and Reject.
- Connections: Google, Fastmail, Slack, WhatsApp, Telegram, OpenRouter and treg
  come with every download. New are iMessage on a Mac, several Google accounts,
  and linking WhatsApp again from its card.
- On-call: talk to a fast agent in the browser.
- Preferences: one system, for all agents or one skill, changed after your yes.
- Speed: screens open with one small read, an open page is sent only what
  changed, and agents use fewer tokens for the same work.
- Safety: every Python package is locked by version and checksum, and Chrome's
  warnings about dangerous sites work in the agents' browser.
- Gone: the agent menu, the Weekly Report, delegation to permanent workers, Task
  step plans, Viewbox and the Broadcast page.

## Limits

- 1.7.0 and earlier cannot update to 2.0.0: their updater refuses the changed
  database and leaves the installation on its version with its data. Install 2.0.0
  as a fresh installation. `./qorqbot restore` takes a backup or a copy only from
  the same version, so it does not bring data over from 1.7.0 either.
- Native Windows/WSL2 host acceptance has not been performed; the ZIP is a
  handoff wrapper, not an installer.
- The Mac package target is `macos14-arm64`; native macOS 14 acceptance is
  unverified. The checks do not prove the downloaded app's first open from a
  browser download, a separate macOS user account or interactive agent sign-in.
  There is no Intel Mac package.
- Chrome: agents' web browsing needs Google Chrome installed on the computer; on
  Windows it has to be the Linux Google Chrome installed inside Ubuntu under
  WSL2. Chrome's lists of dangerous sites arrive a few minutes after a new
  browser profile starts; until then there is no warning.
- Website sign-in through the live view does not support passkeys, security keys,
  file pickers or downloads during a sign-in.
- iMessage has not been tried on a real Mac account in this release's checks. It
  cannot send files, start a new conversation, reply in a thread or react.
- Several Google accounts have not been connected to real accounts in this
  release's checks.
- If you decide Signoffs in Telegram, the recipient and text of WhatsApp, Slack
  and iMessage messages are sent to your Telegram chat. There is no setting to
  keep them out.
- The Watcher is on by default and runs on your own model account.
  `QORQUT_WATCHER_AT=off` switches it off.
- An approved email can wait forever if creating its draft fails once. Pausing and
  resuming a session schedule can run the same slot twice.
- The captcha command needs the owner's own Anti-Captcha key in Settings. Voice
  input needs the owner's own OpenRouter account. The microphone works only with
  the dashboard opened on the same computer or over https.
- Expert agents, Explorer and the Agentic layer view show only in Testing mode.
