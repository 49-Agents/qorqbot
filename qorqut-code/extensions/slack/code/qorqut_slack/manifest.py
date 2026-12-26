import json

_KINDS = ("channels", "groups", "im", "mpim")


def text() -> str:
    scopes = [f"{kind}:{verb}" for verb in ("history", "read") for kind in _KINDS]
    return json.dumps({
        "display_information": {"name": "Qorqbot"},
        "oauth_config": {"scopes": {"user": [*scopes, "users:read", "search:read", "chat:write", "im:write"]}},
        "settings": {
            "event_subscriptions": {"user_events": [f"message.{kind}" for kind in _KINDS]},
            "socket_mode_enabled": True,
            "org_deploy_enabled": False,
            "token_rotation_enabled": False,
        },
    }, indent=2)
