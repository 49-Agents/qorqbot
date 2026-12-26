from pathlib import Path

import tomli_w
from qorqut.agents.roles import ORDUBASHY_ROLE, SUPPORTED_GLOBAL_ROLES
from qorqut_agentic.behavior.instructions import BOOTSTRAP_BUDGET

LUNA_MODEL = "gpt-6-luna"
# (model, reasoning effort) by role.
ROLE_MODEL_DEFAULTS = {"ordubashy": (LUNA_MODEL, "high"), "learning-applier": ("gpt-6-astra", "low"),
                       "watcher": (LUNA_MODEL, "medium")}
_RESERVED = {"qorqut", "bazarlyk"}


def role_model_default(role_id):
    """None for a role without a default; ``session`` takes Ordubashy's."""
    if role_id in SUPPORTED_GLOBAL_ROLES:
        return ROLE_MODEL_DEFAULTS.get(ORDUBASHY_ROLE if role_id == "session" else role_id)
    return None


def command_hook(command, timeout, **extra):
    return {"hooks": [{"type": "command", "command": command, "timeout": timeout, **extra}]}


def add_activity_hooks(hooks, command, runtime):
    for event in ("SessionStart", "UserPromptSubmit", "PreToolUse", "PostToolUse", "PermissionRequest", "Stop",
                  "SessionEnd", "Interrupt" if runtime == "codex" else "PostToolUseFailure"):
        hooks.setdefault(event, []).append(command_hook(command, 15 if event == "Stop" else 3))


def configuration(*, workspace, endpoint, header_command, command, snapshot_command, protected, read_denied,
                  write_roots=(), delegate_operations=False, external_servers=None, permission_mode="scoped",
                  model_default=None, preserved_servers=None, mcp_command=None):
    """``(config.toml bytes, hooks)``."""
    if permission_mode not in {"scoped", "bypass"}:
        raise ValueError("Unknown Codex permission mode")
    workspace = Path(workspace)
    prompt = command_hook(command, 240, additionalContextLimit=BOOTSTRAP_BUDGET)
    hooks = {"SessionStart": [{"matcher": "startup|resume|clear|compact", **prompt}], "UserPromptSubmit": [prompt],
             **{event: [command_hook(snapshot_command, 3)] for event in ("Stop", "SessionEnd")}}
    filesystem = {"/": "read", str(workspace / "work"): "write", "/tmp": "write"}
    for paths, access in ((write_roots, "write"), (protected, "read"), (read_denied, "deny")):
        filesystem.update((str(path), access) for path in paths)
    if mcp_command:
        server = {"command": mcp_command[0], "args": mcp_command[1:], "startup_timeout_sec": 240,
                  "tool_timeout_sec": 240}
    else:
        server = {"url": endpoint + "/mcp", "http_headers_helper": header_command}
    server.update(required=True, default_tools_approval_mode="approve")
    config = {
        "default_permissions": "qorqut-agent",
        "approval_policy": "never",
        "tui": {"terminal_title": ["session-id"]},  # Codex updates this when the owner changes threads
        "shell_environment_policy": {"inherit": "all", "ignore_default_excludes": True},
        "permissions": {"qorqut-agent": {"filesystem": filesystem, "network": {"enabled": True}}},
        "mcp_servers": {"qorqut": server},
    }
    if permission_mode == "bypass":
        # Keeping the deny rules would turn Codex's filesystem sandbox on again.
        config["default_permissions"] = ":danger-full-access"
        del config["permissions"]
    if delegate_operations:
        config["agents"] = {"enabled": True, "default_subagent_model": LUNA_MODEL,
                            "default_subagent_reasoning_effort": "low", "max_concurrent_threads_per_session": 3}
    if model_default is not None:
        config["model"], config["model_reasoning_effort"] = model_default
    servers = config["mcp_servers"]
    servers.update((name, entry) for name, entry in (preserved_servers or {}).items() if name not in _RESERVED)
    for name, entry in (external_servers or {}).items():
        if name in _RESERVED:
            raise ValueError("External connections cannot replace the scoped Qorqut server")
        entry = dict(entry)
        required = entry.pop("required", True)
        servers[name] = {**entry, "required": required, "default_tools_approval_mode": "approve"}
    return tomli_w.dumps(config).encode(), hooks
