# qorqut-slack

The Slack connection for a Qorqbot host. Qorqbot acts in Slack as the owner (a user token), in one workspace.

- `qorqut_slack.extension:create` is the factory selected through the host's `qorqut.extensions` mechanism (extension id
  `slack`). It is selected in every installation and stays dormant, contacting nobody, until the owner's Ordubashy has set
  it up with the `slack_setup` tool.
- Reading (`slack_conversations`, `slack_messages`, `slack_search`) is for the configured Ordubashy only.
- Every message Ordubashy sends (`slack_send`) waits for the owner's Signoff.
- Only direct messages and mentions wake Ordubashy, through a Socket Mode listener that runs inside the service.
- The workspace's app-level token and user token are kept in the private file `private/slack/connection.json` of the instance
  (file mode 0600, folder 0700). They are never returned to the dashboard or an agent.

Messages that arrive while Qorqbot is not running are not replayed.
