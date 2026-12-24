# Slack

A Qorqbot extension for [Slack](https://slack.com). Qorqbot acts in the owner's own Slack workspace as the owner, with the
owner's own keys, in one workspace.

The extension follows the [extension contract](../../docs/EXTENSION-CONTRACT.md). It is one built-in folder:

```
extension.yaml
plugin/skills/slack/SKILL.md
plugin/instructions/setup.md
code/pyproject.toml
code/qorqut_slack/
```

Qorqbot finds it at start, draws its card in Settings, Connections, and supplies the set-up tool, the private folder and the
switch for each agent. The factory, the load and `install` read no key, start no thread and contact nobody. A download carries
the folder and builds no wheel for it.

- Reading (`slack_conversations`, `slack_messages`, `slack_search`) is for the configured Ordubashy only.
- Every message Ordubashy sends (`slack_send`) waits for the owner's Signoff. The owner may change only the text there.
- Only direct messages and mentions wake Ordubashy, through a Socket Mode listener that runs inside the service, only while
  Slack is ready and switched on for an agent. Switching it off stops the listener and keeps the connection; switching it on
  again resumes without setting it up again. An event that names another workspace than the connected one is dropped. When
  Slack no longer accepts the app key the listener stops and the card says Slack needs attention until new keys are given.
- Messages that arrive while Qorqbot is not running are not replayed.

## Connecting

The owner types two keys on the Slack card, or Ordubashy makes the Slack app in the agent browser and hands the keys in with
`extensions_setup` (the guide `plugin/instructions/setup.md` comes with its `status` and `start`):

- the **Slack app token** (`app_token`, starts with `xapp-`, scope `connections:write`), and
- the **Slack user token** (`user_token`, the User OAuth Token, starts with `xoxp-`).

Both are checked with Slack before anything is saved: the user token with `auth.test`, which also names the workspace and the
person, and the app token by asking for a Socket Mode address. Keys Slack refuses are not saved, and a connection that was
ready stays exactly as it was. The keys are bound to the Ordubashy that is configured at that moment.

## What it stores

Slack's private folder, `private/extensions/slack/` of the instance (folders 0700, files 0600):

- `setup.json` holds the two keys exactly as they were typed or handed in. It is read only for a call that needs Slack and is
  never returned to the dashboard or an agent.
- `connection.json` holds what is not secret: the workspace and person Slack named, the Ordubashy it was made for, and when.

Disconnecting stops the listener, ends the user key at Slack (best effort) and removes both files. An installation made before
the contract (an entry in `config/extensions.json`, a record in `private/slack/connection.json`) is carried over at the next
start: the record is split into the two files, both are read back, and only then do the old entry and record go. If the private
folder already holds a different connection, that one is kept and the old record stays where it was; nothing is printed but
one fixed line.

Besides these files Slack keeps no table of its own. A send is a background job of the trusted `slack.send` program, whose
worker and the owner's grant for `slack_send` are made when the keys are accepted.

## What it sends to Slack

Only the owner's Slack, with the user key on the Web API (`auth.test`, `conversations.list`, `conversations.info`,
`conversations.history`, `conversations.replies`, `search.messages`, `users.info`, `conversations.open`, `chat.postMessage`,
`auth.revoke`) and with the app key `apps.connections.open` and then the Socket Mode socket Slack returns.
