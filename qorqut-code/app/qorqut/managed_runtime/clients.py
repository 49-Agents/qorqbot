from __future__ import annotations

import json
import os
import tomllib
from pathlib import Path

from qorqut_operations.contracts import DomainError
from qorqut_operations.roles import LEARNING_APPLIER_ROLE, ORDUBASHY_ROLE, WATCHER_ROLE

from .claude_driver import EFFORT_LEVELS
from .protocol import EFFORTS

CLAUDE = "claude"
CODEX = "codex"
CLIENTS = (CLAUDE, CODEX)
NAMES = {CLAUDE: "Claude Code", CODEX: "Codex"}
BYPASS = "bypass"
DENY = "deny"
CLAUDE_BYPASS_MODE = "bypassPermissions"
CODEX_FULL_ACCESS = ":danger-full-access"

# Claude reserves part of its window for itself, so its own compaction point stays above the handoff limit.
HANDOFF_TOKENS = 400_000
ORDUBASHY_HANDOFF_TOKENS = HANDOFF_TOKENS + 120_000
CLAUDE_COMPACTION_SETTING = {"autoCompactWindow": HANDOFF_TOKENS + 60_000}
ORDUBASHY_CLAUDE_COMPACTION_SETTING = {"autoCompactWindow": ORDUBASHY_HANDOFF_TOKENS + 60_000}
CLAUDE_MEMORY_SETTING = {"autoMemoryEnabled": False}
CLAUDE_CONNECTORS_SETTING = {"disableClaudeAiConnectors": True}
CODEX_PROJECT_DOC_MAX_BYTES = 1_048_576
CODEX_CONTEXT_WINDOW = 2_000_000        # above any model's maximum, which Codex cuts it to: its own compaction is out of reach

CLAUDE_ROLE_DEFAULTS = {
    ORDUBASHY_ROLE: ("opus", "medium"),
    LEARNING_APPLIER_ROLE: ("fable", "medium"),
    "session": ("sonnet", "high"),
    WATCHER_ROLE: ("haiku", "medium"),
}
TAKE_UP_WORK = "Take up your work: read your Todo and inbox and continue."

TABLE = {
    CLAUDE: {
        "provider": "claude",
        "runtime": "claude-code",
        "driver": "qorqut.managed_runtime.claude_driver:ClaudeSession",
        "receipt": "claude",
        "settings": ".qorqut/claude-launch-settings.json",
        "effort_flags": EFFORT_LEVELS,
        "compacted_here": True,
        "own_compaction": {"DISABLE_AUTO_COMPACT": "1"},
        "always": {"CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1", "ENABLE_CLAUDEAI_MCP_SERVERS": "false"},
    },
    CODEX: {
        "provider": "codex",
        "runtime": "codex",
        "driver": "qorqut.managed_runtime.codex_driver:CodexSession",
        "receipt": "codex",
        "settings": ".codex/config.toml",
        "ready_seconds": 0,
        "always_arguments": ["-c", "features.memories=false", "-c", "features.apps=false",
                             "-c", f"project_doc_max_bytes={CODEX_PROJECT_DOC_MAX_BYTES}"],
        "compacted_here": True,
        "own_compaction_arguments": ["-c", f"model_context_window={CODEX_CONTEXT_WINDOW}"],
        "effort_flags": {level: level for level in EFFORTS},
    },
}


class UnknownClient(ValueError):
    pass


def known(client) -> bool:
    return isinstance(client, str) and client in TABLE


def available(client) -> bool:
    return known(client)


def entry(client) -> dict:
    if not known(client):
        raise UnknownClient(str(client)[:40])
    return TABLE[client]


def by_provider(provider):
    return next((name for name, item in TABLE.items() if item["provider"] == provider), None)


def runtime_client(runtime):
    return next((name for name, item in TABLE.items() if item["runtime"] == runtime), None)


def driver(client) -> str:
    return entry(client)["driver"]


def receipt_client(client) -> str:
    return entry(client)["receipt"]


def ready_seconds(client):
    """None: the host's own default; 0: wait until the driver announces the session."""
    return entry(client).get("ready_seconds")


def compacted_here(client) -> bool:
    return known(client) and bool(TABLE[client].get("compacted_here"))


def claude_compaction_setting(*, ordubashy=False) -> dict:
    return {**(ORDUBASHY_CLAUDE_COMPACTION_SETTING if ordubashy else CLAUDE_COMPACTION_SETTING)}


def show_thinking_summaries(environ=None) -> bool:
    name = "QORQUT_SHOW_THINKING_SUMMARIES"
    value = (os.environ if environ is None else environ).get(name, "true").strip().lower()
    if value in ("true", "false"):
        return value == "true"
    raise DomainError("invalid_configuration", f"{name} must be true or false")


def thinking_arguments(client, environ=None) -> list:
    return ["--thinking-display", "summarized"] if client == CLAUDE and show_thinking_summaries(environ) else []


def launch_environment(client, *, own_compaction=False) -> dict:
    """``own_compaction`` (here and below): Qorqbot compacts this conversation itself, so the client must not."""
    item = entry(client)
    return {**item.get("always", {}), **(item.get("own_compaction", {}) if own_compaction else {})}


def own_compaction_arguments(client, own_compaction=False) -> list:
    return [*entry(client).get("own_compaction_arguments", ())] if own_compaction else []


def always_arguments(client) -> list:
    return [*entry(client).get("always_arguments", ())]


def _prepared(workspace, name, parse) -> dict:
    try:
        path = Path(workspace, name)
        found = parse(path.read_text(encoding="utf-8")) if path.stat().st_size <= 1024 * 1024 else None
    except (OSError, ValueError, TypeError):
        found = None
    return found if isinstance(found, dict) else {}


def _claude_permissions(workspace, name) -> dict:
    found = _prepared(workspace, name, json.loads).get("permissions")
    return found if isinstance(found, dict) else {}


def permission_mode(client, workspace) -> str:
    if not known(client) or not workspace:
        return DENY
    settings = TABLE[client]["settings"]
    if client == CODEX:
        full = _prepared(workspace, settings, tomllib.loads).get("default_permissions") == CODEX_FULL_ACCESS
    else:
        full = _claude_permissions(workspace, settings).get("defaultMode") == CLAUDE_BYPASS_MODE
    return BYPASS if full else DENY


def settings_arguments(client, workspace) -> list:
    path = Path(workspace, entry(client)["settings"]) if client == CLAUDE else None
    return ["--settings", str(path)] if path and path.is_file() else []


def allowed_tool_arguments(client, workspace) -> list:
    """Repeated on the command line because Claude Code ignores the prepared rules of a folder that was not trusted."""
    rules = _claude_permissions(workspace, ".claude/settings.json").get("allow") if client == CLAUDE else None
    usable = [rule for rule in (rules if isinstance(rules, list) else ())
              if isinstance(rule, str) and 0 < len(rule) <= 500 and not rule.startswith("-")]
    return ["--allowedTools", *usable[:2000]] if usable else []


def codex_model_effort(model, effort, workspace):
    prepared = _prepared(workspace, TABLE[CODEX]["settings"], tomllib.loads) if workspace else {}

    def default(key):
        value = prepared.get(key)
        return value if isinstance(value, str) and 0 < len(value) <= 100 and value.isprintable() else None

    model = model or default("model")
    effort = effort or default("model_reasoning_effort") or "medium"
    return (model, effort) if model else (None, None)


def role_defaults(client, role_id):
    return CLAUDE_ROLE_DEFAULTS.get(role_id, (None, None)) if client == CLAUDE else (None, None)


def role_launch_choice(client, role_id, model, effort):
    default = role_defaults(client, role_id)
    return model or default[0], effort or default[1]


def launch_arguments(client, model, effort, workspace=None) -> list:
    mode = []
    if client == CODEX:
        model, effort = codex_model_effort(model, effort, workspace)
        effort = TABLE[CODEX]["effort_flags"].get(effort, effort)
        mode = ["--bypass-permissions" if permission_mode(client, workspace) == BYPASS else "--scoped-permissions"]
    elif effort:
        effort = entry(client)["effort_flags"].get(effort)
    return [*(("--model", model) if model else ()), *(("--effort", effort) if effort else ()), *mode]
