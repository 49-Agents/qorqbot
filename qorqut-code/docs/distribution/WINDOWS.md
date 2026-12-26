# Qorqbot on Windows with WSL2

First target: Windows 11 on Intel/AMD 64-bit, with WSL2 and Ubuntu 24.04 installed
by the user. This runs the same Linux package. Qorqbot does not install WSL,
change its global settings or distribute a private Linux image.

If WSL is not set up, follow [Microsoft's WSL installation guide](https://learn.microsoft.com/en-us/windows/wsl/install).
The explicit Ubuntu installation command in administrator PowerShell is:

```powershell
wsl --install -d Ubuntu-24.04
```

Restart if Windows requests it, open Ubuntu, and finish its normal user setup.
Confirm that `wsl --list --verbose` reports version 2 for the chosen distro.
Inside Ubuntu install the application prerequisites:

```sh
sudo apt update
sudo apt install python3.12 python3.12-venv git
```

Download/extract the supplied Linux TAR.GZ **inside your Ubuntu home**, for example
`~/qorqbot`, rather than running it from `/mnt/c`. The ZIP is only a convenient
Windows handoff containing the unchanged Linux archive and this guide. It is
not a native Windows executable or an installer.

```sh
cd ~
# Replace the example path with the downloaded archive's actual Windows path.
tar -xzf '/mnt/c/Users/YOUR_USER/Downloads/qorqbot-VERSION-ubuntu24-x86_64.tar.gz'
cd qorqbot
./qorqbot
```

The dashboard opens in your Windows browser at `http://127.0.0.1:1049` (through
`wslview` if installed, otherwise `explorer.exe`). If it does not open, open that
address yourself. `--no-open` skips the browser and `--port` picks another port;
later starts reuse the last port so running agents keep their address. Your first
visit offers a walkthrough that tours the workspace and ends in Chat, where you meet your first agent. Standard WSL localhost forwarding is required; no firewall or
network configuration is changed by Qorqbot. Ctrl+C stops the foreground app.
Use `./qorqbot stop`, `status` or `verify` inside the Ubuntu folder as needed.

For later starts, open Ubuntu and run `cd ~/qorqbot && ./qorqbot`, or run
`./qorqbot install-command` once and then just `qorqbot` from any folder. It writes
`~/.local/bin/qorqbot`; Ubuntu adds that folder to PATH for new terminals once it exists. All application
state stays under that Linux folder, including `instance/operations/`. Keep it
at the same path after setup. Make a backup before updates and removal.
Do not unregister the WSL distro as an application-uninstall method: that would
delete other Linux data too.

Keep a backup outside the Qorqbot folder. [The backup guide](../BACKUP-AND-RESTORE.md)
says how to make one and how to bring Qorqbot back after a loss. A backup is
restored with the same version of Qorqbot that made it.

A copy of the whole stopped folder is a backup too. To put it back after the
folder is gone, do not only copy it: use `./qorqbot restore --copy`, as the guide
says.

Qorqbot downloads the Linux Claude Code and Codex clients **inside Ubuntu** itself;
you sign in from the dashboard. Optional desktop tools used by agents must be
installed inside Ubuntu.
Agents' web browsing works as in the Linux guide: the package ships the
`agent-browser` tool and agents use Google Chrome installed **inside Ubuntu**
(the Linux `.deb` from google.com/chrome, installed with `sudo apt install ./google-chrome-stable_current_amd64.deb`).
Google Chrome installed in Windows does not count. The Windows browser displays the dashboard; it does not
replace the agent's Linux automation browser. Accounts are user-managed.
WhatsApp is built in, as in the Linux download, and stays dormant until set up by
asking Ordubashy or from Settings > Connections. Fastmail is built in the same way: it needs a
Fastmail API token, which Ordubashy asks the owner for. Telegram is built in too: Ordubashy makes the bot, and the owner
opens the pairing link on its card. No connector is a separate download.
The normal Linux guide covers provider setup and supported updates.

The Linux payload is qualified independently. Actual Windows/WSL launch,
localhost forwarding, restart and data preservation still need a Windows check;
a ZIP built on Linux is not proof of Windows host acceptance. No source upload
or repository visibility change is part of this preparation.

Microsoft also recommends keeping Linux work in the
[WSL filesystem](https://learn.microsoft.com/en-us/windows/wsl/filesystems).
