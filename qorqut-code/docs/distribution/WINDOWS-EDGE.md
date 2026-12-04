# Qorqbot VERSION for Windows and Microsoft Edge

This Windows package runs Qorqbot in Ubuntu on WSL2. Ordubashy uses web tabs in the
Microsoft Edge profile open on your Windows desktop. The Windows companion and
its Playwright dependency are included in this ZIP.

## First-time setup

1. Use Windows 11 on an Intel or AMD 64-bit PC with Microsoft Edge and Windows
   Node.js 22 or later installed (https://nodejs.org/en/download). In PowerShell,
   run `wsl --list --verbose` and check that Ubuntu-24.04 uses WSL version 2.
   To install Ubuntu, run `wsl --install -d Ubuntu-24.04` as administrator.
   Restart if asked and complete Ubuntu's first-time user setup.
2. Extract the entire ZIP to a folder in Windows. Open Ubuntu and run these
   commands. Replace the quoted archive path with the path to the extracted
   TAR.GZ. Use a fresh installation directory.

       sudo apt update
       sudo apt install python3.12 python3.12-venv git
       cd ~
       test ! -e qorqbot && tar -xzf '/mnt/c/Users/YOUR_USER/Downloads/Qorqbot/qorqbot-VERSION-ubuntu24-x86_64.tar.gz'
       cd ~/qorqbot
       ./qorqbot setup

3. In Windows Edge, open edge://inspect/#remote-debugging and enable **Allow
   remote debugging for this browser instance**.
4. Double-click **Start-Edge.cmd** in the extracted Windows folder. Keep its
   window open. It configures your own Ordubashy as the agent with browser-wide
   access. If asked to finish creating Ordubashy first, start Qorqbot as in the
   next step, complete the dashboard setup, rerun Start-Edge.cmd and restart Qorqbot.
5. In Ubuntu, run `cd ~/qorqbot && ./qorqbot`. Open http://127.0.0.1:1049 and
   finish signing in to your own account and agent provider. Ask Ordubashy to
   open a blank tab, check its URL and close it. Approve the debugging connection
   when Edge prompts. Ordubashy can now open and switch web tabs without a picker.

## Later sessions

Start Qorqbot from Ubuntu and run Start-Edge.cmd once per Windows session.
Choose **Ordubashy → Browser → Take over** to pause the agent across Edge tabs
and **Resume agent** to hand control back. Ctrl+C in the companion window
disconnects Windows Edge. To stop the service, run `./qorqbot stop` in Ubuntu.

The launcher uses the default Linux user of Ubuntu-24.04 and the installation
at ~/qorqbot. For a different distro or folder, run
`Start-Edge.cmd DISTRO /absolute/linux/path/to/qorqbot` from Command Prompt.
The licenses shipped with Qorqbot are in the Linux archive. The ZIP also includes
the corresponding source for the bundled WhatsApp helper and Playwright's notices.
