# Qorqbot for Mac — native preparation

First target: Apple silicon (M1 or newer), macOS 14 or newer.
This is a native Python application in a folder, with the existing browser UI.
It does not use a Linux VM. Native Mac acceptance is pending; do not present the
prepared archive as a tested Mac release until the Mac check passes.

The Mac archive is self-contained: it carries its own Python 3.12 with the
libraries already installed, plus git and the agent-browser tool, in
`runtime/venv` and `runtime/native`. Nothing has to be installed first; it does
not need Homebrew or Apple's developer tools. Setting `QORQUT_PYTHON` still
selects another Python 3.12 for the launcher itself.
Qorqbot downloads Claude Code and Codex itself; you sign in to your own account
from the dashboard, in your browser.
Agents' web browsing needs Google Chrome in `/Applications/Google Chrome.app`.
Without it the dashboard says Qorqbot needs Google Chrome, with a Get Chrome
link, and the agents' browser is set up by itself once it is installed. An
existing agent browser keeps the Chrome it was created with. An explicit
`QORQUT_CHROME_EXECUTABLE` overrides this;
`QORQUT_AGENT_BROWSER_EXECUTABLE` replaces the shipped browser tool. Browser
sandboxing remains enabled.

Verify the download against its checksum, then extract to a short writable
folder under your home directory:

```sh
tar -xzf qorqbot-VERSION-macos14-arm64.tar.gz
cd qorqbot
./qorqbot
```

Your browser opens the printed localhost address (`--no-open` skips that;
`--port` picks another port and later starts reuse it). First launch checks the
shipped programs against the package's checksums and creates your records; it
builds nothing and downloads no Chrome. The shipped programs come before your own on the
PATH Qorqbot and its agents use.
Application files are in `runtime/`; records/work are in `instance/operations/`.
Keep the initialized folder at the same path. Roughly 50 bytes or fewer is
recommended because Unix sockets have short path limits.

Use `./qorqbot stop`, `./qorqbot status` and `./qorqbot verify` from another
Terminal. `./qorqbot install-command` writes a `qorqbot` command into Homebrew's
`bin` folder (or `~/.local/bin`) so those work from any folder; the app offers
the same as **Help > Install Terminal Command**. It never replaces a `qorqbot`
file it did not write; `--remove` takes it out again. The app and a Terminal start
share one server: whichever starts second uses the running one, and quitting the
app leaves a Terminal-started server running. Make a backup before updates and removal. The same-schema updater uses a
matching Mac archive and refuses a Linux or other-CPU archive. Updates with
separately installed connectors or changed managed instructions are not yet
supported. The updater closes any open agent sessions first; they start again when you next message the agent. With Terminals (legacy) it refuses while agent terminals run. Stop Qorqbot before removal. Removing the folder removes
its data; user-installed external programs remain installed.

Keep a backup outside the Qorqbot folder. [The backup guide](../BACKUP-AND-RESTORE.md)
says how to make one and how to bring Qorqbot back after a loss. A backup is
restored with the same version of Qorqbot that made it.

A copy of the whole stopped folder is a backup too. To put it back after the
folder is gone, do not only copy it: use `./qorqbot restore --copy`, as the guide
says.

Google Calendar is bundled inactive. WhatsApp is built in with a helper for Apple
silicon and stays dormant until the owner sets it up by asking Ordubashy or from
Settings > Connections. Fastmail is built in in the same way (it needs a Fastmail API token), and so is Telegram: Ordubashy
makes the bot and the owner opens the pairing link on its card. No connector is a separate download, and the Mac archive's
own Python environment carries the Pillow library that Telegram's sent photos are checked with. Use the matching source's
setup guides. Users supply their accounts and provider setup.

## If Qorqbot does not start

Qorqbot says why. Read the last lines in the window where you started it. If
they only name the log, open `instance/logs/application.log` in the Qorqbot
folder. The reason is near its end.

Does a service manager start Qorqbot on your server? Then there is no window,
and the reason is in the log of that service. With systemd, read it with
`journalctl -u NAME`. NAME is the unit that you made.

### An interrupted change must be finished first

This can happen after a crash, a power cut or a full disk. You do not repair any
data by hand.

1. Stop Qorqbot.
2. Near the end of the log you find the message, with one command on a line of
   its own.
3. Copy that whole line, run it in the terminal, and wait for the answer.
4. Start Qorqbot again.

The command finishes only what was already approved and saved. It refuses to run
while Qorqbot is running. It has this form:

```sh
printf '%s\n' '{"operation":"lifecycle.recover","arguments":{}}' | PYTHON -I -B -m qorqut_agentic \
  --root AUTHORED_FOLDER --state STATE_FOLDER --instance-lock LOCK_FILE \
  --overseer-worktrees DRAFT_FOLDER --overseer-states DRAFT_STATE_FOLDER
```

Do not type this form yourself. The words in capitals are placeholders. The
command that Qorqbot shows already has the right paths.

If the command says that Git is still finishing an earlier step, wait 10 minutes
and run it again.

If the command says that it could not finish the change, do not repeat it. Your
data is kept. Save its message, do not delete anything in the Qorqbot folder, and
ask for help with the message.

### Qorqbot is closed

Qorqbot stays closed after a restore, and after a backup by an older version
that did not finish. Make sure that Qorqbot is stopped, then run:

```sh
./qorqbot reopen
```

After that, start Qorqbot again. `reopen` may first ask you about the database
file; its message says what to do. If it cannot open Qorqbot, it says why.
Qorqbot stays closed, and the database is not changed. `./qorqbot status` says why
Qorqbot is closed. You find more in
[the backup guide](../BACKUP-AND-RESTORE.md#if-changes-stay-paused).

### The database file was replaced

Stop Qorqbot before you replace its database file or copy over it. Otherwise
changes can be lost. Qorqbot notices it only at the next backup, so up to a day
later.

The database is three files in `instance/operations/.runtime/`:
`operations.sqlite3`, `operations.sqlite3-wal` and `operations.sqlite3-shm`. They
belong together. Do not put one of them back alone.

If the old three files were only moved aside, the changes are still in them.
Stop Qorqbot and put the old files back, instead of going on with the new one:
move the new files away first, then move all three old files back under their
old names. Then start Qorqbot.

If Qorqbot says that the database file is not the one that it closed, restore a
backup:

1. Stop Qorqbot.
2. Move the whole folder aside: `mv instance/operations instance/operations.old`
3. Restore a backup. All further steps are in
   [the backup guide](../BACKUP-AND-RESTORE.md).

### The disk is full

Free some space, then start Qorqbot again. If Qorqbot was running and paused
changes because the disk was full, they open again by themselves.

## Qualification limits

The Mac code and package can be prepared on Linux, but only a real Mac can prove
initialization, process permissions, agent sessions, browser ownership and safe
updates. Run the native acceptance workflow before making this download public.
macOS hides the environment of Apple platform processes (Finder, Dock,
`/bin/sleep`), even for the same user. The ownership scan used by updates and
connector installation treats those hidden signals as absent, as the Linux scan
does for unreadable `/proc` entries, and counts a process as this folder's when
its executable is inside the folder, its readable environment carries the
folder marker, or an ancestor is such a process. Recent macOS also reports a
different device number through `/dev/fd/N` than `fstat()` for the same file,
so the Darwin descriptor check compares inode, type, size and timestamps.
Ordinary app startup, status and stop use the saved process identity.
The Linux X11/systemd desktop stack is not available on Mac; ordinary Chrome
browser automation is separate. Shared Codex app-server writer-lock attribution,
legacy recovery administration and managed Agentic upgrade paths retain explicit
platform limitations where Linux kernel facilities have no verified equivalent.
The Mac check must record these limits; passing static checks is not native
acceptance. Existing Linux archives remain unchanged.

For the maintainer: export one reviewed source commit, run prepare-local.py,
build the shipped programs once with `macos_tools.py` (pinned, checksummed
sources; a few minutes, needs only Apple's developer tools), run
native_build.py with `--target macos14-arm64 --bundled-tools TOOLS_FOLDER`,
then run `check_posix.py` against the exact archive on an Apple silicon Mac.
The prepared Mac workflow performs that sequence, then opens the built disk
image on clean Macs that have no Homebrew, Python or developer tools and
requires the sign-in screen (`macos_app/first_open_check.sh`). The command-line
distribution itself adds no installer service, updater feed or VM.

What `--bundled-tools` adds to the archive:

- `runtime/venv`: a complete Python 3.12 (python-build-standalone) with every
  library from `requirements.lock` installed and precompiled. It is not a
  virtual environment, so it works wherever the folder is unpacked.
- `runtime/native`: git and
  agent-browser, their licenses in `native/licenses`, and `native/TOOLS.json`
  with the source of Python and git. `macos_tools.py` refuses a program
  that links against anything outside macOS itself. `native_build.py` downloads
  the pinned agent-browser package itself, checks its checksum and that the
  binary runs, and records its version in `runtime/DEPENDENCIES.json`.
- `PAYLOAD.json` records one checksum for each of the two folders. `verify`
  always checks `native`; it checks `venv` until first use, because a later
  installation may add to it.

Without `--bundled-tools` the Mac archive is the earlier kind, which uses the
computer's own Python 3.12 and git, builds a virtual environment on
first launch and ships the pinned agent-browser tool in `runtime/tools`, as the
Linux package does.

## Qorqbot.app and DMG

`tools/distribution/macos_app/build_dmg.py` wraps the exact checked archive in
`Qorqbot.app`, a desktop app built with Electron, and a drag-to-Applications
DMG. The app shows Qorqbot in its own window. It carries the archive unchanged
in `Contents/Resources/qorqbot-payload`; the archive brings its own Python, git
and agent-browser, so the app needs nothing installed on the Mac.

- Opened from the disk image, Downloads or the Desktop, the app first offers to
  move itself to Applications and reopens from there.
- First open: a short "Setting up Qorqbot" screen while the app verifies the
  archive, unpacks it to `~/Qorqbot/qorqbot` (a short path, see above) and runs
  `./qorqbot setup`; this takes a few seconds. Then it starts the server
  on port 1049 (or the next free port on the first launch) and shows the dashboard.
  It remembers that port across restarts so existing agents keep their server address.
  If the saved port is occupied, close the other program and retry.
- Closing the window hides it; the Dock icon brings it back. **Quit** stops the
  local server first. Opening the app again focuses the existing window.
- The **Server** menu shows the status and can stop, start or restart the
  server, open the app and server logs, and reveal the install folder.
  **Help > How Qorqbot Works** explains all of this, including removal.
- A newer app offers to update the installed folder through its own
  `./qorqbot update` with the bundled archive and checksum. When the bundled
  version stores records in a different format (or is built for another Mac
  type), it offers only **Keep Using** the installed version or **Set Up Fresh**:
  setting up fresh moves the current folder aside unchanged, and records, agents
  and settings do not carry over.
- A failure is shown in the window with its details and Try Again, Copy
  Details and Show Log actions. The log is shown only then.
- Links to the dashboard's own pages open new app windows; other links open in
  the default browser. **View > Open in Browser** shows the dashboard there.
- Only the dashboard gets web permissions (notifications, clipboard), and of
  media only the microphone, for voice input; never the camera or the screen. The
  signed app carries the `com.apple.security.device.audio-input` entitlement and
  a microphone purpose string: macOS asks once, and a refusal is changed in
  **System Settings > Privacy & Security > Microphone**. Without the entitlement
  a hardened-runtime app gets a silent microphone and no prompt (Qorqbot
  1.6.0 and 1.6.1, the first signed releases).
- iMessage sends through the Messages app, so the signed app also carries the
  `com.apple.security.automation.apple-events` entitlement and a purpose string.
  macOS asks once when the owner turns iMessage on; a refusal is changed in
  **System Settings > Privacy & Security > Automation**. Reading Messages needs
  **Full Disk Access** there, which macOS never asks for by itself.
- The app log is `~/Qorqbot/launcher.log`; the server log stays in
  `instance/logs/application.log`.

Building needs Node.js 22.12+ with npm (Electron and electron-builder are pinned
in `electron/package-lock.json`) and librsvg for the icon and the disk image
window's background (`dmg-background.svg`). `build_dmg.py` prepares those and
the archive, then electron-builder packages and signs the app and lays out the
disk image window:

```sh
brew install librsvg node
python3.12 tools/distribution/macos_app/build_dmg.py \
  --archive /abs/qorqbot-VERSION-macos14-arm64.tar.gz --output /abs/dmg-out
```

The DMG is about 145 MB because Electron includes Chromium. Electron's license
and Chromium's third-party notices are copied into the app's Resources.

Without an identity the signature is ad-hoc. A downloaded copy of such a build
is quarantined, so macOS blocks the first open; users choose **System Settings
> Privacy & Security > Open Anyway** once (right-click > Open no longer bypasses
this on macOS 15 and newer). Opening without that block requires an Apple
Developer ID. Apple's notary service opens the package inside the app and the
wheels inside the package, so every program and library in them must be signed
too: pass `--sign-identity` to `native_build.py` when the package is built, then
`--identity "Developer ID Application: ..."` and `--notary-profile NAME` (from
`xcrun notarytool store-credentials`) to `build_dmg.py` to sign the app with the
hardened runtime (`entitlements.plist`), notarize and staple. The Mac workflow's
`notarize` input does all of this with the repository's Developer ID secrets,
then checks the ticket with `stapler validate` and `spctl`. Release downloads
are built this way since 1.6.0.

Tests (macOS):

```sh
(cd tools/distribution/macos_app/electron && npm ci && npm test)   # install/start/stop engine
python3.12 -X pycache_prefix=~/.cache/qorqut-tests/pycache -m unittest discover -s tools/distribution/macos_app/tests   # builder, full DMG build
```

The `macos_app` tests are not one of the runner's suites, so the command stays a raw
unittest invocation; the compile-cache prefix is the shared one described in
[Running tests](../../README.md#running-tests).
