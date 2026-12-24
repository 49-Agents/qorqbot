"""The one small table of what differs between the agent clients a managed session can run: Claude Code and Codex.

Everything in ``manager.py``, ``host.py`` and ``native_chat/adapters.py`` that differs between the two clients asks this table,
keyed on the *effective client* of the agent (``options.effective_client``). Claude is driven by ``claude_driver.ClaudeSession``
(``claude -p`` over stream-json), Codex by ``codex_driver.CodexSession`` (``codex app-server`` over stdio).

Per client:

``provider``       the archive/selection provider name (``claude`` or ``codex``); also what a bound session's ``provider`` says
``runtime``        the profile ``runtime`` value that names this client (``claude-code`` or ``codex``)
``driver``         ``module:Class`` of the driver the host loads
``receipt``        the client name written in input receipts
``environment``    the name of the executable override environment variable (``agent_cli_install.EXECUTABLE_ENVIRONMENT``)
``efforts``        the effort levels the client's own command line accepts, and how the others are written (``minimal`` for Claude)
``compacted_here`` whether Qorqbot compacts this client's conversations itself (``native_chat/compaction.py``, asked through
                   ``compacted_here``): both clients
``own_compaction`` the variables that switch the client's own automatic compaction off (``launch_environment``); absent when
                   the client has no such switch (Codex)
``own_compaction_arguments`` the command-line arguments that keep the client's own automatic compaction out of the way when
                   Qorqbot compacts the conversation itself (``own_compaction_arguments``): Codex's raised context window
``always``         the variables every session of the client is started with (``launch_environment``): Claude Code's own
                   memory is off, because what an agent has to keep is filed in Qorqbot's records
``always_arguments`` the same for a client that takes it on its command line (``always_arguments``): Codex's own memory
                   is off, and it reads the whole instruction file

``CLAUDE_ROLE_DEFAULTS`` is the model and effort Claude Code starts each role on when the owner has stored none (``role_launch_choice``).
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import tomllib

from qorqut_operations.contracts import DomainError
from qorqut_operations.roles import LEARNING_APPLIER_ROLE, ORDUBASHY_ROLE, WATCHER_ROLE

CLAUDE, CODEX = "claude", "codex"
# Keep the Claude Code fallback window above each agent's handoff limit. Claude reserves some of this
# window for its own work. Managed sessions disable its automatic compaction by default.
HANDOFF_TOKENS = 400_000
ORDUBASHY_HANDOFF_TOKENS = HANDOFF_TOKENS + 120_000
CLAUDE_COMPACTION_SETTING = {"autoCompactWindow": HANDOFF_TOKENS + 60_000}
ORDUBASHY_CLAUDE_COMPACTION_SETTING = {"autoCompactWindow": ORDUBASHY_HANDOFF_TOKENS + 60_000}


def claude_compaction_setting(*, ordubashy=False) -> dict:
    """The Claude Code ``autoCompactWindow`` fallback setting, kept above this agent's handoff limit."""
    return dict(ORDUBASHY_CLAUDE_COMPACTION_SETTING if ordubashy else CLAUDE_COMPACTION_SETTING)
# Claude Code's own memory (notes it keeps for itself under its configuration folder) is off in everything Qorqbot starts.
CLAUDE_MEMORY_OFF = {"CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1"}
CLAUDE_MEMORY_SETTING = {"autoMemoryEnabled": False}
# The connectors of the owner's Claude account (Gmail, Calendar and whatever else is connected on claude.ai) are off in
# everything Qorqbot starts: an agent works through Qorqbot's own tools and extensions, and the account's connectors only
# add their tool names to every agent's list. Checked in Claude Code 2.1.329 with ``claude mcp list``: with the variable,
# and separately with the setting, no claude.ai connector is listed where nine lines were before. The variable is set on the
# process Qorqbot starts; the setting in the prepared launch settings (``bootstrap/preparation.py``) says the same for a
# client started from the agent's terminal. The owner's own Claude Code keeps its connectors.
CLAUDE_CONNECTORS_OFF = {"ENABLE_CLAUDEAI_MCP_SERVERS": "false"}
CLAUDE_CONNECTORS_SETTING = {"disableClaudeAiConnectors": True}
# Thinking summaries: the models Qorqbot runs return each thinking block empty unless the client asks the API for a summary. The
# Trace reads the text from the session file, so a managed Claude Code session is started with ``--thinking-display summarized``.
# It is an installation setting, on by default: ``QORQUT_SHOW_THINKING_SUMMARIES`` in the service's environment (``true`` or
# ``false``); off, the client gets no argument and keeps its own default. Summaries are the model's own short account, never
# the raw chain of thought. Checked on Claude Code 2.1.329 with claude-sonnet-5-5, one run each, started the way the driver starts
# it (``-p --input-format stream-json --output-format stream-json --verbose``) on a question that needs reasoning: with
# ``showThinkingSummaries`` alone in ``--settings`` the thinking block in the session file had text length 0 (signature 1224);
# with ``--thinking-display summarized`` and no such key it had text length 462 (signature 1436). The setting is therefore not used.
THINKING_SUMMARIES_VARIABLE = "QORQUT_SHOW_THINKING_SUMMARIES"
THINKING_DISPLAY_ARGUMENTS = ("--thinking-display", "summarized")


def show_thinking_summaries(environ=None) -> bool:
    """Whether the installation has Claude Code keep thinking summaries: on unless the service's environment says ``false``."""
    value = (os.environ if environ is None else environ).get(THINKING_SUMMARIES_VARIABLE, "true").strip().lower()
    if value not in {"true", "false"}:
        raise DomainError("invalid_configuration", f"{THINKING_SUMMARIES_VARIABLE} must be true or false")
    return value == "true"


def thinking_arguments(client, environ=None) -> list:
    """The command-line arguments that make the client keep thinking summaries: Claude Code's ``--thinking-display summarized``
    while the installation setting is on. Nothing for Codex, and nothing when the setting is off."""
    return list(THINKING_DISPLAY_ARGUMENTS) if client == CLAUDE and show_thinking_summaries(environ) else []


# Codex's own memory (``memories_1.sqlite`` under its folder), the same way, as command-line configuration.
CODEX_MEMORY_OFF = ("-c", "features.memories=false")
# The apps (connectors) of the owner's ChatGPT account, the same way and for the same reason as Claude's account connectors
# above. Checked in Codex 0.167.0 (``codex -c features.apps=false features list``): ``apps`` reads false where it is true
# without the override.
CODEX_APPS_OFF = ("-c", "features.apps=false")
# Codex stops reading the instruction file (``AGENTS.md``) at 32 KiB by default and says nothing of the rest; Qorqbot writes that
# file itself, so the whole of it is read. Checked in Codex 0.170.0 with ``codex debug prompt-input``: on the command line it
# applies whether or not Codex trusts the agent's folder, and to agents prepared before this change. Every Codex session gets
# it, whether or not Qorqbot compacts its conversation.
CODEX_PROJECT_DOC_MAX_BYTES = 1_048_576
CODEX_WHOLE_INSTRUCTIONS = ("-c", f"project_doc_max_bytes={CODEX_PROJECT_DOC_MAX_BYTES}")
# Codex has no switch that turns its own automatic compaction off: it compacts when the context reaches the lower of 90% of the
# window and the usable window it reports. When Qorqbot compacts a Codex conversation itself the window setting is raised far
# above any model's maximum, so Codex's own compaction point is out of reach and only Qorqbot's rule (``limit``) fires. Codex
# cuts the number back to the model's own maximum. Checked on Codex 0.170.0 inside a Qorqbot installation with one of OpenAI's
# models (window 272,000, maximum 872,000): the reported window is 828,400, the whole flow ran twice (asked just above
# 300,000, once in the middle of a turn, filed, replaced) and Codex never compacted by itself, where the same model unraised
# compacts at 244,800. The same flow ran three times with a model served by another provider through a model file. Two
# limits. A model whose maximum equals its window cannot be raised: it compacts by itself as before, and the driver reports
# it. A model file that names no maximum gets the whole number (a reported window of 1,600,000), so ``limit`` is then
# capped at HANDOFF_TOKENS (ORDUBASHY_HANDOFF_TOKENS for Ordubashy) whatever that model can really hold.
CODEX_CONTEXT_WINDOW = 2_000_000
CODEX_OWN_COMPACTION = ("-c", f"model_context_window={CODEX_CONTEXT_WINDOW}")
CLIENTS = (CLAUDE, CODEX)
NAMES = {CLAUDE: "Claude Code", CODEX: "Codex"}
# Owner-chosen Claude Code startup defaults: (model, effort) by role. A model or effort the owner has stored for an agent always wins
# over its role's default, each on its own; a role not listed here, and Codex (whose role defaults come from its prepared
# configuration, ``bootstrap/codex_config.py``), have none.
CLAUDE_ROLE_DEFAULTS = {
    ORDUBASHY_ROLE: ("opus", "medium"),
    LEARNING_APPLIER_ROLE: ("fable", "medium"),
    "session": ("sonnet", "high"),
    WATCHER_ROLE: ("haiku", "medium"),
}
# What an agent is sent when it is started and nothing else is waiting for it (Ordubashy's start or restart of an agent, the
# Start action of a terminal). Every such place sends this line and no other.
TAKE_UP_WORK = "Take up your work: read your Todo and inbox and continue."

TABLE = {
    CLAUDE: {"provider": "claude", "runtime": "claude-code", "driver": "qorqut.managed_runtime.claude_driver:ClaudeSession",
             "receipt": "claude", "settings": ".qorqut/claude-launch-settings.json",
             # ``claude --effort`` takes low, medium, high, xhigh, max (checked against ``--help`` of 2.1.269 and 2.1.327);
             # Qorqbot's ``minimal`` is the lowest of them.
             "effort_flags": {"minimal": "low", "low": "low", "medium": "medium", "high": "high", "xhigh": "xhigh", "max": "max"},
             # Checked in Claude Code 2.1.328: with it set the client compacts neither at its limit nor while idle, whatever
             # its ``autoCompactEnabled`` setting says; the manual ``/compact`` stays.
             "compacted_here": True, "own_compaction": {"DISABLE_AUTO_COMPACT": "1"},
             # Checked in Claude Code 2.1.329: with it set the client gets no memory folder in its prompt and writes no notes
             # there, whatever the owner's own Claude settings say. It is set on the process Qorqbot starts and nowhere else,
             # so the owner's own Claude Code keeps its memory. ``autoMemoryEnabled`` in the prepared launch settings
             # (``bootstrap/preparation.py``) says the same for a client started from the agent's terminal.
             "always": {**CLAUDE_MEMORY_OFF, **CLAUDE_CONNECTORS_OFF}},
    # Codex: model and effort reach the driver as ``--model`` / ``--effort`` in the arguments (it reads and strips them); the permission mode comes from the
    # prepared ``.codex/config.toml`` (full access = ``bypass``), not from a Claude settings file. The host is ready only when the
    # driver announces the thread (``ready_seconds`` 0): ``session_started`` comes right after ``thread/start``.
    CODEX: {"provider": "codex", "runtime": "codex", "driver": "qorqut.managed_runtime.codex_driver:CodexSession",
            "receipt": "codex", "settings": ".codex/config.toml", "ready_seconds": 0,
            # Checked in Codex 0.167.0 (``codex features list``): the override wins over ``memories = true`` in the
            # ``config.toml`` of the client's own folder. The feature is off unless a configuration turns it on.
            "always_arguments": [*CODEX_MEMORY_OFF, *CODEX_APPS_OFF, *CODEX_WHOLE_INSTRUCTIONS],
            "compacted_here": True, "own_compaction_arguments": list(CODEX_OWN_COMPACTION),
            "effort_flags": {name: name for name in ("minimal", "low", "medium", "high", "xhigh", "max", "ultra")}},
}
# Whether a driver exists for the client.
DRIVER_READY = {CLAUDE: True, CODEX: True}
CODEX_CONFIG = ".codex/config.toml"
CODEX_FULL_ACCESS = ":danger-full-access"
CODEX_DEFAULT_EFFORT = "medium"

BYPASS, DENY = "bypass", "deny"
CLAUDE_BYPASS_MODE = "bypassPermissions"


class UnknownClient(ValueError):
    """A client name that is not in the table."""


def entry(client) -> dict:
    try:
        return TABLE[client]
    except (KeyError, TypeError):
        raise UnknownClient(str(client)[:40]) from None


def known(client) -> bool:
    return isinstance(client, str) and client in TABLE


def available(client) -> bool:
    """Whether a managed session can be run with this client now (its driver exists)."""
    return bool(known(client) and DRIVER_READY.get(client))


def by_provider(provider):
    """The client whose archive provider is ``provider`` (a bound session's ``provider``), or None."""
    return provider if known(provider) and TABLE[provider]["provider"] == provider else None


def runtime_client(runtime):
    """The client a profile ``runtime`` names, or None."""
    for name, item in TABLE.items():
        if item["runtime"] == runtime:
            return name
    return None


def driver(client) -> str:
    return entry(client)["driver"]


def receipt_client(client) -> str:
    return entry(client)["receipt"]


def effort_argument(client, effort):
    """How ``effort`` is written for this client, or None when the client has no such level (it is then not passed)."""
    return entry(client)["effort_flags"].get(effort) if effort else None


def codex_defaults(workspace):
    """``(model, effort)`` of the agent's prepared ``.codex/config.toml`` (only those two keys are read); None for a missing or
    unusable one."""
    try:
        path = Path(workspace) / CODEX_CONFIG
        if path.stat().st_size > 1024 * 1024:
            return None, None
        document = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None, None
    found = (document.get("model"), document.get("model_reasoning_effort"))
    return tuple(value if isinstance(value, str) and 0 < len(value) <= 100 and value.isprintable() else None for value in found)


def codex_model_effort(model, effort, workspace):
    """The pair Codex is started with: always both or neither. The owner's choice first, then the prepared configuration's own
    defaults for what is empty. A chosen model with no effort anywhere gets ``medium``; an effort with no model to go with is not
    passed (the prepared configuration still carries its own)."""
    default_model, default_effort = codex_defaults(workspace) if workspace else (None, None)
    model, effort = model or default_model, effort or default_effort
    if model and not effort:
        effort = CODEX_DEFAULT_EFFORT
    return (model, effort) if model and effort else (None, None)


def role_defaults(client, role_id):
    """``(model, effort)`` a session of this client starts with for this role when the owner has stored neither; ``(None, None)`` for
    Codex and for any role without a default."""
    return CLAUDE_ROLE_DEFAULTS.get(role_id, (None, None)) if client == CLAUDE else (None, None)


def role_launch_choice(client, role_id, model, effort):
    """The ``(model, effort)`` a session is started with: the stored ``model`` and ``effort`` where there is one, and for each
    that is empty, the default of the agent's role (``role_defaults``)."""
    default_model, default_effort = role_defaults(client, role_id)
    return model or default_model, effort or default_effort


def launch_arguments(client, model, effort, workspace=None) -> list:
    """The command-line flags a chosen model and effort add. Claude: ``--model <model>`` and ``--effort <level>``. Codex: both
    ``--model`` and ``--effort`` together (see ``codex_model_effort``; the driver reads and removes them), plus the permission
    mode of the prepared configuration, which the driver would otherwise read from the same file."""
    arguments = []
    if client == CODEX:
        model, effort = codex_model_effort(model, effort, workspace)
        if model:
            arguments += ["--model", model, "--effort", effort_argument(client, effort) or effort]
        arguments.append("--bypass-permissions" if permission_mode(client, workspace) == BYPASS else "--scoped-permissions")
        return arguments
    if model:
        arguments += ["--model", model]
    written = effort_argument(client, effort)
    if written:
        arguments += ["--effort", written]
    return arguments


def launch_environment(client, *, own_compaction=False) -> dict:
    """The variables this table adds to the client's environment: those every session of the client gets (``always``),
    and with ``own_compaction`` (Qorqbot compacts this session's conversation itself, ``native_chat/compaction.py`` decides
    that) those that switch the client's automatic compaction off. Nothing for a client with neither (Codex)."""
    item = entry(client)
    return {**(item.get("always") or {}), **((item.get("own_compaction") or {}) if own_compaction else {})}


def own_compaction_arguments(client, own_compaction=False) -> list:
    """The command-line arguments added when Qorqbot compacts this session's conversation itself (``own_compaction``): Codex's
    raised context window (``CODEX_OWN_COMPACTION``). Nothing otherwise, and nothing for Claude Code (its switch is a variable)."""
    return list(entry(client).get("own_compaction_arguments") or ()) if own_compaction else []


def compacted_here(client) -> bool:
    """Whether Qorqbot compacts this client's conversations itself (``native_chat/compaction.py``). False for an unknown client."""
    return known(client) and bool(TABLE[client].get("compacted_here"))


def always_arguments(client) -> list:
    """The command-line arguments every session of the client is started with, before the others."""
    return list(entry(client).get("always_arguments") or ())


def settings_arguments(client, workspace) -> list:
    """``--settings <file>`` with the agent's prepared launch settings, for the client that takes one (Claude) and only when the file
    exists. Codex reads its prepared ``.codex/config.toml`` through the driver."""
    if client != CLAUDE:
        return []
    path = Path(workspace) / entry(client)["settings"]
    return ["--settings", str(path)] if path.is_file() else []


def ready_seconds(client):
    """How long the client's process must have stayed up before the host counts as ready, or None for the host's own default.
    0 (Codex) waits for the driver's ``session_started``, which comes right after ``thread/start``."""
    return entry(client).get("ready_seconds")


PROJECT_SETTINGS = ".claude/settings.json"
MAX_ALLOW_ENTRIES, MAX_ALLOW_LENGTH = 2000, 500


def allowed_tool_arguments(client, workspace) -> list:
    """``--allowedTools <rule>...`` carrying the ``permissions.allow`` rules of the agent's prepared ``.claude/settings.json``.

    Claude Code ignores those rules while the folder has not been trusted (the trust dialog is gone from managed sessions and
    ``~/.claude.json`` is not Qorqbot's to edit), which would leave a ``dontAsk`` agent unable to use any of its tools. Rules given on
    the command line apply whether or not the folder is trusted. Read afresh at every launch, so they always match what
    preparation wrote last. Nothing for another client, and nothing for a missing, oversized or malformed file (fail closed: the
    agent then only gets what its mode allows). Deny rules need no help: they are honoured from an untrusted folder."""
    if client != CLAUDE:
        return []
    try:
        path = Path(workspace) / PROJECT_SETTINGS
        if path.stat().st_size > 1024 * 1024:
            return []
        rules = json.loads(path.read_text())["permissions"]["allow"]
    except (OSError, ValueError, KeyError, TypeError):
        return []
    if not isinstance(rules, list):
        return []
    rules = [item for item in rules if isinstance(item, str) and item and not item.startswith("-") and len(item) <= MAX_ALLOW_LENGTH]
    return ["--allowedTools", *rules[:MAX_ALLOW_ENTRIES]] if rules else []


def permission_mode(client, workspace) -> str:
    """``bypass`` when the agent's prepared settings say so, otherwise ``deny``. Fails closed: a missing, unreadable or
    unrecognised file is ``deny``. Claude: ``.qorqut/claude-launch-settings.json`` ``permissions.defaultMode`` is
    ``bypassPermissions``; Codex: the prepared ``.codex/config.toml`` has ``default_permissions`` ``:danger-full-access``."""
    if not known(client) or not workspace:
        return DENY
    try:
        path = Path(workspace) / entry(client)["settings"]
        if path.stat().st_size > 1024 * 1024:
            return DENY
        if client == CODEX:
            return BYPASS if tomllib.loads(path.read_text(encoding="utf-8")).get("default_permissions") == CODEX_FULL_ACCESS else DENY
        value = json.loads(path.read_text())
        mode = value["permissions"]["defaultMode"]
    except (OSError, ValueError, KeyError, TypeError, UnknownClient):
        return DENY
    return BYPASS if mode == CLAUDE_BYPASS_MODE else DENY
