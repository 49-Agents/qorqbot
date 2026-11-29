# Release 1.6.4

Published on November 29, 2026 as a
[GitHub release](https://github.com/49-Agents/qorqbot/releases/tag/v1.6.4).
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

## Changes since 1.6.1

- WhatsApp: WhatsApp is part of every download and on in every installation,
  but dormant: no helper runs and nothing contacts WhatsApp until it is set up.
  The owner asks the coordinator, Ordubashy, to set up WhatsApp, or presses Link
  phone in Settings, Connections, and scans the code on the WhatsApp card with
  the phone; the app finishes the rest by itself, also after a restart. The code
  never appears in a tool result, a log or a thread. Once set up, the
  coordinator reads WhatsApp, and every send waits for the owner's Signoff. The
  helper is built for Linux and for Apple silicon Macs.
- Extensions: the foundation for add-ons with one id and one folder is in place.
  [The extension contract](../EXTENSION-CONTRACT.md) describes the folder, its
  manifest, skills, instructions, workflows, hooks and nudges, record types,
  code, tools, set-up, database tables and download bundles, and
  `python -m qorqut.extension_contract <folder>` checks a folder against it.
  Qorqbot finds such folders at start, turns each on or off per agent, and
  can install, update and remove a downloadable one with one restart, after the
  owner's approval or from its Connections card. No extension in this form ships
  with 1.6.4 and the release carries no index of downloadable extensions, so
  Connections and the agents' tools are unchanged for now.
- Chat and voice input: Chat holds the owner's messages, the reply that ends a
  turn and the message of a card. Text an agent writes between tool calls is
  no longer a message; the newest such line shows in the activity line above
  the input while the agent works, and Testing mode shows everything as before.
  While a message is recorded, a small waveform and the elapsed time sit inside
  the input. Send during a recording stops it, turns it into text and sends it;
  a spinner replaces the microphone while the recording is turned into text,
  and the stop square is larger. A failed transcription shows the service's own
  reason, such as a low OpenRouter balance. The input area folds away when the
  pointer is not over the chat and it is not in use, and always shows on touch
  screens; pointing at the chat puts the caret in its input unless another field
  has it. The chat has no scrollbar. Lists in agent text nest by indentation.
  Focus notes have a 48px floating microphone in the bottom right corner, which
  puts the words at the caret, and Ctrl+Shift+Space works there while the notes
  have the caret.
- Signoffs and Focus: in Chat and record threads a Signoff is one row with its
  icon, title, state and age; a click, Enter or Space opens it in Focus, where
  all reading and answering happens. Files, tables, CRM tables and Task records
  that a Signoff links to show as pills under its text, and a click opens one
  over the right pane, with Open and a minimize button. Signoff text renders
  markdown. A browser-action Signoff shows the live browser in its card, and
  Done and Could not do it are the same size. A proposed instruction change
  from the learning agent's weekly review has plain Approve and Reject buttons
  with an optional note. On the Focus row, calendar chips sit at the right end,
  after due reminders and Signoffs, the chip row keeps a thin scroll bar's room
  so it does not move, and the Desktop launcher shows only in Testing mode.
- Calendar, Journal and files: the Calendar opens from a launcher beside Notes
  on the Focus row instead of its own tab, sits on the pane without a frame, and
  closes with the launcher or Notes. The launcher, the view and calendar links
  exist only while a calendar is connected. The calendar fits the whole day
  without scrolling where the pane is tall enough, the border between its
  sidebar and the days can be dragged (double-click resets it), and its arrows
  and mini month are plain chevrons and numbers. PDFs show in the browser's own
  PDF viewer in the file viewer and in Signoff attachments. The Journal, shown in
  Testing mode, lists pages one line each in Pinned, This month and month
  groups, and shows a page in a reading column.
- First run and setup: on Linux the first start prints three lines and writes
  the rest to `instance/logs/setup.log`, showing the failing step and the log's
  path if set-up fails. Missing Python 3.12, venv support and Git are named
  together with one install command. The Linux README starts with what a new
  user needs. The welcome tour has no Journal or Calendar step, the message that
  opens an agent's first session stays in Chat, and the Focus line names a
  workflow in plain words, such as "Getting set up". The coordinator's first
  conversation writes one line per card, no notes meant for itself and one
  greeting, and its form's button says Send. Claude Code sign-in from Windows
  Terminal under WSL opens a clean sign-in page link.
- Browser: the agents' browser runs on the Google Chrome installed on the
  computer; Chromium does not count. Qorqbot no longer downloads its own Chrome.
  Where Google Chrome is missing, the dashboard and the Settings card say
  "Qorqbot needs Google Chrome so your agents can work on the web." with a Get
  Chrome link, the notice goes by itself once Chrome is installed, and the
  browser is then created with nothing to press. An agent that tries the browser
  in that state is told to ask the owner to install it.
- Agents: on Claude Code, a call to a tool that a not yet loaded skill covers is
  refused, naming the skill, until the agent has read that skill; after three
  refused rounds for one skill in a conversation its calls go through, and a
  fault in the check never blocks a call. Codex agents now get Qorqbot's own
  compaction at 300,000 tokens like Claude Code agents, read their whole
  instruction file instead of the first 32 KiB, and show the role command as a
  command in Chat. Two skills no longer assume Telegram is present.
- Context filing: a queued edit runs on the newest revision unless an input
  ahead of it changed what it touches, and two personal-record saves to
  different facts both go through. A filing that fails for a passing reason is
  retried by itself after 1, 5 and 15 minutes; one that still fails is left
  blocked with a notice while later inputs go on. Recorded Actions are filed as
  one digest per day after the day ends, not one run each, and the filer is told
  that the installation's own agents are not entities to file.
- Mac app: when the bundled version changes the database schema, the app no
  longer offers an update that the folder updater would refuse. It offers to
  keep using the installed version or to set up the new one fresh, moving the
  old folder aside unchanged, and says that records do not carry over. If an
  update is refused for another reason, the installed version starts with a
  notice. The dashboard's voice input can use the microphone: macOS asks once,
  and only the dashboard gets audio, never the camera or the screen.
- Speed: the attention queue and reply indicators check access once per poll
  instead of once per thread, answer an unchanged poll with "not modified" and
  build reply indicators once per pair of polls.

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
  installations with separately installed connectors. 1.6.4 changes the
  database schema and managed agent instructions, so the updater refuses
  a 1.6.1 or earlier installation and leaves it on its version with its data.
  Install 1.6.4 as a fresh installation; no migration from another download is
  provided.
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
