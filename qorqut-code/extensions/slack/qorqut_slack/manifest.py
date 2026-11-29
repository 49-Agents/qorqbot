"""The Slack app manifest Ordubashy creates the workspace app from: user token only, no bot, Socket Mode."""

from __future__ import annotations

import json

USER_SCOPES = ["channels:history", "groups:history", "im:history", "mpim:history", "channels:read", "groups:read",
               "im:read", "mpim:read", "users:read", "search:read", "chat:write", "im:write"]
USER_EVENTS = ["message.channels", "message.groups", "message.im", "message.mpim"]

MANIFEST = {
    "display_information": {"name": "Qorqbot"},
    "oauth_config": {"scopes": {"user": USER_SCOPES}},
    "settings": {
        "event_subscriptions": {"user_events": USER_EVENTS},
        "socket_mode_enabled": True,
        "org_deploy_enabled": False,
        "token_rotation_enabled": False,
    },
}


def text() -> str:
    """The manifest as indented JSON text (a new string each call)."""
    return json.dumps(MANIFEST, indent=2)
