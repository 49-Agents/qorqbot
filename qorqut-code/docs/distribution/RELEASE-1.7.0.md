# Release 1.7.0

Published on December 2, 2026 as a
[GitHub release](https://github.com/49-Agents/qorqbot/releases/tag/v1.7.0).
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

## Changes since 1.6.5

- Extensions: an extension can be built in or downloadable. A downloadable
  extension is installed, updated or removed from its card in Settings,
  Connections, or by Ordubashy after the owner approves a card; Qorqbot
  restarts once to apply it, keeps a backup of what it replaces, and keeps the
  extension's own data when it is removed unless the owner asks otherwise.
  Extensions are switched on or off for each agent.
- treg is built in: agents look up live data through it when a task needs it
  (search results, keyword and backlink numbers, company and contact details,
  social profiles and web pages), each lookup capped, and an installation that
  had the separate treg package keeps its settings.
- Slack: a built-in Slack connection, dormant until Ordubashy sets it up with
  the owner.
- Context filing: filing into shared Context follows the agents. In Settings,
  Model/Provider, a Context filing row under the agents' rows chooses the client
  (Automatic by default: the client Ordubashy uses, or whichever of Claude Code
  and Codex is ready) and the model (by default claude-sonnet-5-5 or
  gpt-6.1-terra). A client that is not installed or signed in is named in the
  blocked input's message, with where to fix it.
- Google: Ordubashy approves Google's consent page himself during set-up, and
  the All caught up pop-up is gone.
- Signoffs: the first Signoff is pointed out once, a Signoff's browser view
  fits its pane and has a full-screen view, and a full attachment view sits
  exactly over its pane at any zoom.
- Settings: the privacy line under the Settings heading is gone; the privacy
  details stay in About & privacy.
- System layer: the code that differs between Linux, Mac and Windows is kept in
  one layer, which runs its own checks on each system.

## Limits

- Native Windows/WSL2 host acceptance has not been performed; the ZIP is a
  handoff wrapper, not an installer.
- GitHub Actions checks the Mac archive and DMG build on a `macos-15`
  Apple-silicon runner, then opens the built disk image on clean `macos-15` and
  `macos-26` runners with Homebrew, Python, tmux, Node.js and Apple's developer
  tools taken away; the app must move itself to Applications, set itself up and
  show the sign-in screen. The package target stays `macos14-arm64`; native
  macOS 14 acceptance is unverified. The checks do not prove the downloaded app's
  first open from a browser download, a separate macOS user account or
  interactive agent sign-in. The DMG is signed with a Developer ID and notarized
  by Apple, and the runner checks its ticket and Gatekeeper's verdict. There is
  no Intel Mac package.
- Updates are manual (`./qorqbot update ARCHIVE --sha256 HASH`) and refuse changed
  database schemas or managed instruction contents, running terminals and
  installations with separately installed connectors. 1.7.0 changes the
  managed agent instructions, so the updater refuses a 1.6.5 or earlier
  installation and leaves it on its version with its data. Install 1.7.0 as a
  fresh installation; no migration from another download is provided.
- Chrome: agents' web browsing needs Google Chrome installed on the computer; on
  Windows it has to be the Linux Google Chrome installed inside Ubuntu under
  WSL2, and the notice's Get Chrome link, opened in Windows, offers the Windows
  installer, which does not count. After Chrome is installed the browser can
  take up to two minutes to be created. Qorqbot never turns the sandbox off.
  Running on the installed Google Chrome has not been checked on a real Mac,
  and the browser features are not checked on Windows/WSL2.
- Website sign-in through the live view does not support passkeys, security keys,
  file pickers or downloads during a sign-in. Cookie refusal misses some
  banners, such as accept-or-pay walls and two-step refusals outside English,
  German, French, Spanish, Italian and Dutch.
- The captcha command needs the owner's own Anti-Captcha key in Settings. Voice
  input needs the owner's own OpenRouter account and sends the recording to it
  for transcription; OpenRouter runs it on Groq first and on another provider
  when Groq cannot serve it. The microphone works only with the dashboard opened
  on the same computer or over https.
- WhatsApp is built in. Telegram and Fastmail remain optional connector
  bundles; they are separate downloads and are not part of this release unless
  rebuilt and checked against its final archive.
- Gmail and Google Calendar need the owner's own Google account and an app made
  in it during set-up; they have not been connected to a real Google account
  in this release's checks. Slack needs the owner's own Slack app, made during
  set-up, and has not been connected to a real workspace in these checks.
- Downloadable extensions are installed from an index of downloadable
  extensions; this release does not publish one, so none is offered for
  download yet.
- Context filing with Claude Code has not been run against a real account in
  this release's checks.
