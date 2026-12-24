"""Codex file formats for the shared prepared agent configuration."""

from pathlib import Path

import tomli_w
from qorqut.agents.roles import ORDUBASHY_ROLE, SUPPORTED_GLOBAL_ROLES
from qorqut_agentic.behavior.instructions import BOOTSTRAP_BUDGET

LUNA_MODEL = "gpt-6-luna"

# Owner-chosen Codex startup defaults: (model, reasoning effort) by supported global role.
ROLE_MODEL_DEFAULTS = {
    "ordubashy": (LUNA_MODEL, "high"),
    "learning-applier": ("gpt-6-astra", "low"),
    "watcher": (LUNA_MODEL, "medium"),
}


def role_model_default(role_id):
    """The startup default of a supported global role; None for any other role."""
    if role_id not in SUPPORTED_GLOBAL_ROLES:
        return None
    return ROLE_MODEL_DEFAULTS.get(ORDUBASHY_ROLE if role_id == 'session' else role_id)


def add_activity_hooks(hooks, command, runtime):
    """Append the production session-activity hooks for one native runtime."""
    events = ['SessionStart', 'UserPromptSubmit', 'PreToolUse', 'PostToolUse',
        'PermissionRequest', 'Stop', 'SessionEnd']
    events += ['Interrupt'] if runtime == 'codex' else ['PostToolUseFailure']
    for event in events:
        hooks.setdefault(event, []).append({'hooks': [{'type': 'command', 'command': command, 'timeout': 15 if event == 'Stop' else 3}]})


def configuration(*, workspace, endpoint, header_command, command, snapshot_command,
                  protected, read_denied, write_roots=(), delegate_operations=False,
                  external_servers=None, permission_mode="scoped", model_default=None,
                  preserved_servers=None, mcp_command=None):
    if permission_mode not in {"scoped", "bypass"}:
        raise ValueError("Unknown Codex permission mode")
    workspace = Path(workspace)
    hooks = {
        "SessionStart": [{"matcher": "startup|resume|clear|compact", "hooks": [{
            "type": "command", "command": command, "timeout": 240,
            "additionalContextLimit": BOOTSTRAP_BUDGET}]}],
        "UserPromptSubmit": [{"hooks": [{"type": "command", "command": command,
            "timeout": 240, "additionalContextLimit": BOOTSTRAP_BUDGET}]}],
    }
    for event in ("Stop", "SessionEnd"):
        # SessionEnd also stops this session's inbox delivery process.
        hooks[event] = [{"hooks": [{"type": "command", "command": snapshot_command,
                                    "timeout": 3}]}]
    filesystem = {"/": "read", str(workspace / "work"): "write", "/tmp": "write"}
    filesystem.update({str(path): "write" for path in write_roots})
    filesystem.update({str(path): "read" for path in protected})
    filesystem.update({str(path): "deny" for path in read_denied})
    # MCP and hook helpers run in the host, not in model-issued shell commands.
    config = {
        "default_permissions": "qorqut-agent",
        "approval_policy": "never",
        # Native current-view metadata for Chat/Terminal attachment. Unlike the
        # launch arguments, Codex updates this when the owner changes threads.
        "tui": {"terminal_title": ["session-id"]},
        # Preserve the operator-provided terminal environment for shell tools.
        # Never serialize credential values into this generated configuration.
        "shell_environment_policy": {"inherit": "all", "ignore_default_excludes": True},
        "permissions": {"qorqut-agent": {"filesystem": filesystem,
            "network": {"enabled": True}}},
        "mcp_servers": {"qorqut": ({"command": mcp_command[0], "args": mcp_command[1:],
            "startup_timeout_sec": 240, "tool_timeout_sec": 240, "required": True,
            "default_tools_approval_mode": "approve"} if mcp_command else {
            "url": endpoint + "/mcp", "http_headers_helper": header_command, "required": True,
            "default_tools_approval_mode": "approve"})},
    }
    if permission_mode == "bypass":
        # An explicit operator selection. Retaining deny rules here makes Codex
        # re-enable its filesystem sandbox even when Full Access is selected.
        config["default_permissions"] = ":danger-full-access"
        config["approval_policy"] = "never"
        del config["permissions"]
    if delegate_operations:
        config["agents"] = {
            "enabled": True,
            "default_subagent_model": LUNA_MODEL,
            "default_subagent_reasoning_effort": "low",
            "max_concurrent_threads_per_session": 3,
        }
    if model_default is not None:
        # Startup defaults only: never inject model flags into interactive launches.
        config["model"], config["model_reasoning_effort"] = model_default
    # Foreign servers found in the previous file are kept verbatim.
    for name, server in (preserved_servers or {}).items():
        if name not in {"qorqut", "bazarlyk"}:
            config["mcp_servers"][name] = server
    # Role-declared connections are required unless the entry marks itself
    # optional. Credentials are referenced by helper or variable name only.
    for name, server in (external_servers or {}).items():
        if name in {"qorqut", "bazarlyk"}:
            raise ValueError("External connections cannot replace the scoped Qorqut server")
        entry = dict(server)
        required = entry.pop("required", True)
        config["mcp_servers"][name] = {**entry, "required": required,
            "default_tools_approval_mode": "approve"}
    return tomli_w.dumps(config).encode(), hooks
