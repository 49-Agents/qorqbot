# Setting up iMessage

Press Turn on here, or ask Ordubashy to. It works only on a Mac with the Messages app signed in, and needs two switches in System Settings > Privacy & Security: Full Disk Access, to read your messages, and Automation, to send the ones you approve.

Everything stays on this Mac. Nothing is linked and there is no code or key.

1. Ask the owner to be at the Mac Qorqbot runs on: macOS asks its questions on that screen, and only the owner may answer them.
   Never try to change these settings yourself.
2. Full Disk Access comes first. The owner opens System Settings, Privacy & Security, Full Disk Access, and switches on
   Qorqbot (or Terminal, if Qorqbot was started there). macOS applies it when Qorqbot starts again. Tell the owner plainly that
   this switch lets Qorqbot read any file of theirs, not only Messages; macOS has no narrower one.
3. Start it with `extensions_setup` (action `start`), or the owner presses Turn on on the iMessage card in Settings,
   Connections. macOS then asks whether Qorqbot may control Messages; the owner presses Allow. Nothing is sent.
4. If the card says it needs attention, its sentence names the missing switch. After the owner has set it, start again, or
   they press Try again.
5. When it is ready, `imessage_read` is available to you, and any message you propose with `imessage_send` is sent only after the
   owner approves it. The owner can hide chats from you under Chat privacy on the card.
