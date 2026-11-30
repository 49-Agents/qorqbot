# Release 1.6.5

Published on November 29, 2026 as a
[GitHub release](https://github.com/49-Agents/qorqbot/releases/tag/v1.6.5).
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

## Changes since 1.6.4

- Gmail: the owner asks Ordubashy to connect Gmail, in the set-up conversation
  or any time in Chat. After one approval card, Ordubashy makes the owner's own
  Google app in the agent browser (the owner signs in to Google in the live
  view; Ordubashy never types a password) and connects it. Ordubashy then reads,
  searches and tidies the mail (labels, archive, bin, drafts); every email he
  sends, replies or forwards waits for the owner's Signoff, and nothing is
  deleted for good. The Google card in Settings, Connections shows the
  connected address and can disconnect it.
- Mail engine: the email engine is built in and runs with every installation.
  About every ten minutes it checks every connected mailbox for new mail and
  gives Ordubashy one note with the senders and subjects, after he finishes
  what he is focused on.
- Google Calendar: it uses the same Google connection as Gmail and comes with
  the Google extension; the separate Google Calendar package is gone, and an
  installation that had it keeps working. A calendar change that invites or
  notifies other people waits for the owner's Signoff; answering an invitation
  does not.
- Walkthrough: the tour is shorter. It introduces Ordubashy and Focus, then goes
  straight to the first message in Chat, where Ordubashy asks a few questions
  and connects the owner's tools.
- Reminders: every agent's reminders back off, and snoozed work stays quiet.
- Files and Signoffs: video files play in the file viewer and in Signoff
  attachments. A Signoff keeps its scroll position while the owner types in its
  comment box, and its text boxes refit when their width changes. Learning
  proposals carry their own icon.
- Calendar and Focus: the calendar card in Focus has a comment box, and the
  calendar's month column can be hidden.
- Pop-ups are one compact line, and the new-version notice is an ordinary
  pop-up.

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
  installations with separately installed connectors. 1.6.5 changes the
  managed agent instructions, so the updater refuses a 1.6.4 or earlier
  installation and leaves it on its version with its data. Install 1.6.5 as a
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
  in this release's checks.
