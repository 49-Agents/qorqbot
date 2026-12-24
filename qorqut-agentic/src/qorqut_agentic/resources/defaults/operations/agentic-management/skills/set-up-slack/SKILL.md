---
name: set-up-slack
description: Connect the owner's Slack so Ordubashy can read and search it, send as the owner after a Signoff, and hear about new direct messages and mentions; check it, fix it or disconnect it.
read_for: Connecting, checking, fixing or disconnecting the owner's Slack
---

# Set up Slack

With Slack connected you read and search the owner's Slack, send messages as
the owner (every send waits for their Signoff), and are told about new direct
messages and mentions. Other messages wake nobody; you read them when asked.

## Check first

Call `extensions_setup` with extension `slack` and action `status`.

- `ready`: it is already on. Tell the owner Slack is connected, in one line,
  then see Using it.
- `not_set_up` or `setting_up`: connect it (below).
- `needs_attention`: Slack no longer accepts a saved key or the link dropped.
  Connect it again (below); the new keys replace the old ones.

## Connecting

You do all of it in the agent browser. The owner copies, pastes and opens
nothing; they only sign in to the right Slack workspace if it asks.

1. Read the set-up guide that `extensions_setup` gives with `status` (and
   with `start`) while Slack is not set up. It holds the app settings text (the
   manifest) and names the two keys you must bring back: `app_token` and
   `user_token`.
2. Open Slack's app page, api.slack.com/apps, in the agent browser, with the
   owner signed in to the workspace (`website_sign_in`, as in Connect tools).
3. Get the owner's Signoff before you create the app, as for any change on a
   signed-in site. Then create a new app from that settings text in their
   workspace.
4. Make an app-level token with the `connections:write` scope.
5. Install the app to the workspace and approve it. Read the User OAuth Token.
6. Call `extensions_setup` with extension `slack`, action `give` and both
   tokens in `values`, as `app_token` (the app-level token) and `user_token`
   (the User OAuth Token). Qorqbot checks both with Slack before it keeps them.

Work the Slack pages out yourself; do not ask the owner where to click. Never
write either token in Chat, a note, a Task or anywhere except that one call.

If the workspace needs an admin to approve apps, or the owner may not create
apps, tell them so in one line and record it as open. Do not look for a
workaround.

## Confirm

Call `extensions_setup` with extension `slack` and action `status`. Report
connected only when it says `ready`, in one line. If it does not, say so and
what it names.

## Using it

- `slack_conversations` lists channels and direct messages with their ids.
- `slack_messages` reads one conversation; `slack_search` searches all.
- `slack_send` sends. Use the exact conversation id from
  `slack_conversations`. It always waits for the owner's Signoff; never say a
  message was sent until the outcome says so.
- New direct messages and mentions reach you as inbox notes without the text.
  Read them with `slack_messages`.

## Disconnecting

Disconnecting is the owner's, on the Slack card in Settings, Connections.
Tell them so when they ask.
