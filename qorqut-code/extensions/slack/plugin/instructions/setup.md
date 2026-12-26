# Setting up Slack

Slack connects to the owner's own workspace with two keys: an app-level token (starts with `xapp-`, scope
`connections:write`) and the User OAuth Token (starts with `xoxp-`). You make the Slack app and read both keys in the agent
browser yourself. The owner copies, pastes and opens nothing; they only sign in to the right Slack workspace if it asks.

1. Call `extensions_setup` with action `status`. If Slack is `ready`, tell the owner the workspace in one line and stop.
2. Open Slack's app page, api.slack.com/apps, in the agent browser with the owner signed in to the workspace
   (`website_sign_in`, as in Connect tools).
3. Get the owner's approval before you create the app, as for any change on a signed-in site. Then create a new app from
   this manifest in their workspace:

```json
{
  "display_information": {
    "name": "Qorqbot"
  },
  "oauth_config": {
    "scopes": {
      "user": [
        "channels:history",
        "groups:history",
        "im:history",
        "mpim:history",
        "channels:read",
        "groups:read",
        "im:read",
        "mpim:read",
        "users:read",
        "search:read",
        "chat:write",
        "im:write"
      ]
    }
  },
  "settings": {
    "event_subscriptions": {
      "user_events": [
        "message.channels",
        "message.groups",
        "message.im",
        "message.mpim"
      ]
    },
    "socket_mode_enabled": true,
    "org_deploy_enabled": false,
    "token_rotation_enabled": false
  }
}
```

4. Make an app-level token with the `connections:write` scope.
5. Install the app to the workspace and approve it. Read the User OAuth Token.
6. Hand both keys in with `extensions_setup` (action `give`, values `app_token` and `user_token`). Qorqbot checks both with
   Slack before it keeps them, and keeps them in Slack's private folder. Never write either key in Chat, a note, a Task or
   anywhere except that one call.
7. Call `extensions_setup` with action `status` and report Slack connected only when it says `ready`, in one line with the
   workspace.

Work the Slack pages out yourself; do not ask the owner where to click. If the workspace needs an admin to approve apps, or
the owner may not create apps, tell them so in one line and record it as open. Do not look for a workaround.

If Slack says `needs_attention`, Slack no longer accepts a saved key or the link dropped. Make or read the keys again and
hand them in again; the new keys replace the old ones, and a pair Slack refuses changes nothing. Disconnecting is the
owner's, on the Slack card in Settings, Connections.
