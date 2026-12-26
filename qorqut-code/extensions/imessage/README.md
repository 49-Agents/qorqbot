# iMessage

A Qorqbot extension for the Messages app of the Mac Qorqbot runs on. The owner's Ordubashy reads it, and proposes messages that
leave only after the owner approves each one. It is WhatsApp's idea with another source, and it uses WhatsApp's own code for
paging, search, previews, chat privacy, opening files and set-up (`requires.extensions: [whatsapp]`; WhatsApp need not be set up).

- **Only on a Mac.** On any other system the card says **Not available** and no tool reaches an agent.
- **Reading** (`imessage_read`, `imessage_media`) opens `~/Library/Messages/chat.db` read-only, with a time limit. Nothing is
  copied but a file an agent opens, into that agent's downloads. Where macOS keeps a message's text only in `attributedBody`,
  it is decoded from there.
- **Sending** (`imessage_send`) is an ordinary Signoff. The approved job goes once to the Messages app through `osascript`, with the
  conversation and the text as arguments, never as part of the script. The database then tells whether Messages sent it. A
  send that cannot be confirmed ends as unconfirmed and is never repeated.

## Setting it up

The owner presses **Turn on** on the card, or asks Ordubashy. Qorqbot checks two permissions of macOS and never changes them:

- **Full Disk Access**, to read the database. It lets Qorqbot read every file of the owner's; macOS has no narrower switch for it.
- **Automation > Messages**, to send. macOS asks the first time.

Both are in System Settings > Privacy & Security, under Qorqbot, or under Terminal when Qorqbot was started there.

## What differs from WhatsApp

- A chat is named by phone number, email address or group name. The database holds no contact names, and Contacts is not read.
- Files, new conversations, thread replies and reactions cannot be sent.
- `changes` tells new messages only, not later edits or unsends.
- Hiding a chat hides it from agents. It deletes nothing in Messages.
- The approval names the conversation, not the account it goes out from: Messages chooses iMessage, SMS or RCS itself.

## What it stores

In `private/extensions/imessage/`: `connection.json` (which Ordubashy, and since when) and `privacy.json` (the hidden and send-only
chats). Disconnect removes the first and keeps the second. A Qorqbot backup holds neither, so after a restore choose the hidden
chats again before you use iMessage.
