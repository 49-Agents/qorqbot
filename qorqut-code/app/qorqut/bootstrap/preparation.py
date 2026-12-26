"""Generate CLI integration from one registered agent and pinned artifact set."""

from __future__ import annotations

from qorqut.agents import role_workflow
from qorqut.agents import cleanup_workflow
from qorqut.agents.context import project_directory
from qorqut.agents.roles import ORDUBASHY_ROLE, SUPPORTED_GLOBAL_ROLES
from qorqut.composition.locations import project_code, project_root

from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import re
import secrets
import sys
import subprocess
import tomllib
from typing import Any, Callable

import yaml
from qorqut_agentic.behavior import instructions as runtime_instructions

from qorqut.catalog.packages import content_hash, files_digest, relative_path
from qorqut_operations.contracts import DomainError, Principal, new_id, utc_now
from qorqut_operations.projects.hierarchy import lineage
from qorqut_operations.storage import safe_io
from qorqut_system import private_files as _private_files
from qorqut_system import programs as _programs
from .client import auth_headers, path_has_symlink, service_url
from . import email_guidance
from qorqut import agent_cli_install
from .tool_permissions import (VERSION as TOOL_CONFIGURATION_VERSION, fingerprint as tool_fingerprint,
                               permissions as tool_permissions, preparation_lock)

# One minimum per client, owned by the installer: what the setup screen calls Ready is what preparation accepts.
MINIMUM_CLAUDE_VERSION = agent_cli_install.MINIMUM_VERSIONS["claude"]
MINIMUM_CODEX_VERSION = agent_cli_install.MINIMUM_VERSIONS["codex"]
RUNTIMES = ("claude-code", "codex")
# External MCP connections come only from installed extensions (resolver.native_connections); a registered role may
# declare one by name, and any name that no installed extension provides is refused (see external_connections). A
# previously prepared entry stays managed (see previous_connections) and is removed on the next authorized preparation.
INTEGRATION_DIRECTORY = ".qorqut/integrations"
# What Claude Code offers that no agent works with: its question dialog (an agent asks the owner through a question
# Signoff), workflow scripts, and the helper agent types that are never called (general-purpose and web-fetch stay). A
# denied tool or helper type is not described to the agent at all.
DENIED_CLAUDE_TOOLS = ("AskUserQuestion", "Workflow", "Agent(claude)", "Agent(Explore)", "Agent(Plan)", "Agent(statusline-setup)")
# Claude Code's own tools for session lists, review reports and timed wake-ups. Ordubashy works through Qorqut's tools
# instead.
ORDUBASHY_DENIED_CLAUDE_TOOLS = ("ListAgents", "ReportFindings", "ScheduleWakeup")
# Files that earlier versions wrote the start text to, or produced it with. AGENTS.md carries it now and nothing reads these, so a
# copy left in an agent's folder is removed at the next preparation rather than left to be read as current rules.
RETIRED_START_FILES = (".qorqut/startup-instructions.md", ".qorqut/startup-context.md", ".qorqut/startup-skills.md",
                       ".qorqut/always-skills.py")
# The role skill earlier versions installed for both clients. The work loop is the last section of AGENTS.md now, so the copy an
# earlier preparation wrote is removed at the next one (only the file that preparation recorded; an owner's own files stay).
RETIRED_SKILL = "role"
RETIRED_SKILL_FILES = tuple(f"{root}/{RETIRED_SKILL}/SKILL.md" for root in (".claude/skills", ".agents/skills"))
# Every project's description, beside the start files of a session that carry only those of its Tasks' projects.
PROJECT_INDEX = "PROJECTS.md"

def compatibility_report(version: str) -> dict:
    match = re.fullmatch(r"(?:Claude Code\s+)?(\d+)\.(\d+)\.(\d+)(?: \(Claude Code\))?", version.strip())
    parsed = tuple(map(int, match.groups())) if match else None
    supported = parsed is not None and parsed >= MINIMUM_CLAUDE_VERSION
    return {"supported": supported, "version": version, "minimum_version": ".".join(map(str, MINIMUM_CLAUDE_VERSION)),
            "required_features": ["http_mcp_headers_helper", "project_skills", "session_start_context", "prompt_guard", "reload_skills",
                                  "stop_hook_correction"],
            "verification": "version_and_generated_contract", "live_session_observed": False}


def runtime_compatibility(runtime: str, version: str) -> dict:
    if runtime == "claude-code":
        return compatibility_report(version)
    if runtime != "codex":
        raise DomainError("unsupported_runtime", "Unsupported agent CLI")
    match = re.fullmatch(r"codex-cli (\d+)\.(\d+)\.(\d+)", version.strip())
    parsed = tuple(map(int, match.groups())) if match else None
    return {"supported": parsed is not None and parsed >= MINIMUM_CODEX_VERSION,
            "version": version, "minimum_version": ".".join(map(str, MINIMUM_CODEX_VERSION)),
            "required_features": ["http_mcp_headers_helper", "project_skills", "hooks", "session_queue"],
            "verification": "version_and_generated_contract", "live_session_observed": False}


def checkpoint_protocols(reports: dict) -> dict:
    """Per-client protocol 1 enablement, recorded in the local registration."""
    from .features import checkpoint_supported
    return {runtime: 1 if reports[runtime]["supported"] and checkpoint_supported(_agent_cli(provider)) else 0
            for runtime, provider in (("claude-code","claude"),("codex","codex"))}


def _agent_cli(provider: str) -> str:
    """The CLI to probe: the one a managed session would start (``agent_cli_launch.locate``: Qorqbot's own copy, else the owner's own
    that the installer accepts), else the bare name."""
    from qorqut import agent_cli_launch
    return agent_cli_launch.locate(provider) or provider


def installed_versions() -> dict[str, str]:
    versions = {}
    for runtime, provider in (("claude-code", "claude"), ("codex", "codex")):
        try:
            versions[runtime] = subprocess.run([_agent_cli(provider), "--version"], check=True,
                capture_output=True, text=True, timeout=10).stdout.strip()
        except (OSError, subprocess.SubprocessError):
            versions[runtime] = ""
    return versions


def file_runtime(name: str) -> str | None:
    """The client a generated file belongs to, or ``None`` when both use it (AGENTS.md is the start file of both: CLAUDE.md
    imports it)."""
    if name in {"CLAUDE.md", ".mcp.json"} or name.startswith(".claude/"):
        return "claude-code"
    if name in {".qorqut/codex-hook"} or name.startswith((".codex/", ".agents/")):
        return "codex"
    return None


def managed_skill_directories(workspace: Path, *, runtime=None):
    for directory in (".claude/skills", ".agents/skills"):
        if runtime is not None and file_runtime(directory + "/") != runtime:
            continue
        root = workspace / directory
        if root.exists():
            yield from sorted(path for path in root.iterdir()
                              if path.name.startswith("qorqut-"))


def managed_skill_file(name: str) -> bool:
    return name == runtime_instructions.SNAPSHOT or name.startswith((".claude/skills/qorqut-", ".agents/skills/qorqut-",
                            *(directory + "/" for directory in cleanup_workflow.SKILL_DIRECTORIES)))


def managed_integration_file(name: str) -> bool:
    return name.startswith(INTEGRATION_DIRECTORY + "/")


def external_connections(resolver, data) -> list[str]:
    """Only a registered role may declare an external connection, and only one an installed extension provides; an
    installed extension may also serve the general roles it names without the role package declaring it."""
    role = resolver.catalog.get("role", data["role"])
    declared = list(role.manifest.get("external_connections", []) or [])
    available = getattr(resolver, "native_connections", None) or {}
    unknown = sorted(set(declared) - set(available))
    if unknown:
        raise DomainError("invalid_configuration", "Unknown external connection: " + ", ".join(unknown))
    served = {name for name, connection in available.items() if role.manifest.get("id") in connection.roles}
    return sorted({*declared, *served})


def extension_registration(resolver, agent_id) -> dict:
    """What the activity hook notes per root turn for the hooks of the agent's extensions: the operations named in
    ``if_used``/``unless_used``, and whether a message started the turn (for ``stop`` entries). Each key is written only
    when it is needed, so an agent with no extension in effect gets the registration it had before extensions."""
    from qorqut import extension_hooks
    entries = extension_hooks.entries_for(getattr(resolver, "extensions", None), agent_id)
    watched = extension_hooks.watched_tools(entries)
    return {**({"extension_watched_tools": watched} if watched else {}),
            **({"extension_owner_turn": True} if extension_hooks.needs_owner_turn(entries) else {})}


def _contribution_path(name, owned) -> str:
    """A generated helper must stay under the managed integration directory with a plain relative path."""
    parts = name.split("/") if isinstance(name, str) else ()
    if (not name.startswith(INTEGRATION_DIRECTORY + "/") or name.endswith("/") or any(part in {"", ".", ".."} for part in parts)
            or "\0" in name or name in owned):
        raise DomainError("invalid_configuration", "An extension helper path must be unique and stay under the managed integration directory")
    return name


def _preserved_connections(workspace: Path, managed: set[str]):
    """Foreign MCP servers and tool-enable names survive re-preparation.

    Claude and Codex entries are preserved separately, verbatim in their own
    format; `existing` names every server found in either configuration.
    """
    servers, enabled, existing, codex_servers = {}, [], set(), {}
    try:
        document = json.loads(safe_io.read_bytes(workspace / ".mcp.json"))
    except (OSError, ValueError, DomainError):
        document = None
    if isinstance(document, dict) and isinstance(document.get("mcpServers"), dict):
        existing = set(document["mcpServers"])
        servers = {name: entry for name, entry in document["mcpServers"].items() if name not in managed}
    try:
        settings = json.loads(safe_io.read_bytes(workspace / ".claude/settings.json"))
    except (OSError, ValueError, DomainError):
        settings = None
    if isinstance(settings, dict) and isinstance(settings.get("enabledMcpjsonServers"), list):
        enabled = [name for name in settings["enabledMcpjsonServers"] if isinstance(name, str) and name not in managed]
    try:
        codex = tomllib.loads(safe_io.read_bytes(workspace / ".codex/config.toml").decode())
    except (OSError, ValueError, DomainError):
        codex = None
    if isinstance(codex, dict) and isinstance(codex.get("mcp_servers"), dict):
        existing |= set(codex["mcp_servers"])
        codex_servers = {name: entry for name, entry in codex["mcp_servers"].items() if name not in managed}
    return servers, enabled, existing, codex_servers


def _bytes(value: Any) -> bytes:
    return (json.dumps(value, indent=2, sort_keys=True, ensure_ascii=True) + "\n").encode()


def _absolute_rule(path: Path) -> str:
    """The path as Claude Code spells an absolute rule on this system: ``//`` and a POSIX form, which Windows reads with
    a lower-case drive letter (``//c/Users/alice``). Unix writes what it wrote before."""
    return _programs.rule_path(path)


@dataclass(frozen=True)
class Projection:
    files: dict[str, bytes]
    metadata: dict


def _project_code_root(resolver, project) -> Path | None:
    """The project's existing code tree, or ``None`` when it has none; every global may carry out explicitly assigned code work."""
    code = project_code(resolver.paths, project)
    if path_has_symlink(code) or (code.exists() and not code.is_dir()):
        raise DomainError("preparation_error", "Project code directory must be a local directory inside its registered workspace")
    return code if code.exists() else None


def skill_projection(resolver, data, originals=None) -> tuple[dict, dict]:
    """Managed skill files for both CLIs and each selected skill's materialization hash."""
    view = resolver.require_agentic_view()

    def read():
        metadata, bodies = resolver.managed_skills(
            data, selection=data["agentic_selection"],
            in_effect=tuple(tuple(item) for item in data.get("extensions_in_effect", ())), originals=originals)
        files = {directory + name + "/" + relative_path(path): body
                 for name, resources in bodies.items() for path, body in resources.items()
                 for directory in (".claude/skills/", ".agents/skills/")}
        selected = {item["name"]: item["materialization_hash"] for item in metadata}
        if selected != {item["name"]: item["materialization_hash"] for item in data["skills"]}:
            raise DomainError("agentic_revision_conflict", "Managed skills changed after configuration resolution", retryable=True)
        files[runtime_instructions.SNAPSHOT] = view.runtime_instructions().bytes()
        return files, selected

    files, selected = view.consistent(read, revision=data["agentic_catalog_revision"])
    # The core-generated Qorqbot guide travels with the managed skills, so full preparation and skill refresh both keep it.
    from . import qorqbot_guide
    return {**files, **qorqbot_guide.skill_files()}, selected


def core_generated_skill(name: str) -> bool:
    """A skill folder Qorqut writes itself, outside the agent's managed skill selection (bootstrap/qorqbot_guide.py)."""
    from . import qorqbot_guide
    return name == qorqbot_guide.SKILL_NAME


def seed_instance_guidance(resolver, data) -> dict:
    """Validate the imported canonical mail guide; preparation never seeds a second copy."""
    validated = {}
    view = resolver.require_agentic_view()
    for grant in data["plugins"]:
        if grant["id"] == email_guidance.PLUGIN_ID:
            root = email_guidance.home(resolver.paths, agentic_view=view)
            prefix = "plugins/imported-email-management/guidance/email/"
            for name in sorted(email_guidance.GUIDE_FILES):
                resource = view.layer.catalog.read_resource("imported-email-management", "guidance/email/" + name,
                                                            selection=data["agentic_selection"])
                if resource["encoding"] != "utf-8" or resource["root_path"] != prefix + name:
                    raise DomainError("agentic_resource_unavailable", "Imported email guide is invalid")
            validated[grant["id"]] = {"path": str(root), "seeded": False, "source": "agentic"}
    resolver.check_agentic_revision(data["agentic_catalog_revision"])
    return validated


SHELL_FILES = (".qorqut/agent-shell.bash", ".qorqut/zsh/.zshenv", ".qorqut/zsh/.zshrc")


def _terminal_mode(resolver) -> bool:
    """True while this installation runs agents in terminals. Asked at call time: the owner can switch while the service runs.
    An import here, not at module level, so that managed preparation never loads the terminal side."""
    from qorqut.managed_runtime import mode
    return mode.is_terminal(getattr(resolver, "paths", None))


def _cli_wrappers(launch_settings: str, consent_marker: str, workspace: str, trust_command: str = ":") -> str:
    """The claude wrapper, valid in both bash and zsh. Every argument is already shell-quoted.

    Qorqbot's options and trust refresh apply only when the shell is physically in this agent's
    workspace root (``workspace``, an absolute path): the same folder as ``pwd -P`` reports, compared exactly. From any other
    folder, a subfolder of the workspace included, ``claude`` runs unchanged with the owner's own arguments, and
    so it does when the current folder cannot be determined.

    ``trust_command`` re-records folder trust for this workspace before each launch while the owner's consent exists
    (``python -m qorqut.agent_trust ensure``): another program that rewrites ``~/.claude.json`` from an older copy, such
    as another running Claude Code session, can drop the entry between the consent and the owner typing claude."""
    return (
        'unalias claude 2>/dev/null || true\n'
        # The trailing x keeps a path's own trailing newlines from being dropped by the command substitution. ``builtin``
        # skips the owner's own cd and pwd, and the cd output (a zsh chpwd hook or AUTO_PUSHD can print) is discarded.
        '_qorqbot_in_agent_root() { local here root; case ' + workspace + ' in /*) ;; *) return 1 ;; esac; '
        'here=$(builtin pwd -P 2>/dev/null && printf x) || return 1; '
        'root=$(builtin cd -P -- ' + workspace + ' >/dev/null 2>&1 && builtin pwd -P && printf x) || return 1; '
        '[ "$here" = "$root" ]; }\n'
        '_qorqbot_prelaunch() { if [ -f ' + consent_marker + ' ]; then ' + trust_command + ' >/dev/null 2>&1 || true; fi; }\n'
        # Qorqbot's own downloaded copy never updates itself. When the session was created while our copy was the selected one,
        # QORQBOT_MANAGED_CLAUDE names it (the stable path, qorqut/agent_cli_launch.py) and that file is what runs, with its
        # no-update settings, wherever the owner's shell files put their own CLIs on PATH. Without the marker, or when it no
        # longer names an executable file, the claude found on PATH runs exactly as before. Quoted expansion keeps any path
        # safe; ``command`` skips this function.
        '_qorqbot_run_claude() { local m=${QORQBOT_MANAGED_CLAUDE:-}; '
        'if [ -n "$m" ] && [ "${m#/}" != "$m" ] && [ -f "$m" ] && [ -x "$m" ]; then '
        'DISABLE_AUTOUPDATER=1 DISABLE_UPDATES=1 "$m" "$@"; else command claude "$@"; fi; }\n'
        'claude() { if ! _qorqbot_in_agent_root; then _qorqbot_run_claude "$@"; return $?; fi; _qorqbot_prelaunch; '
        '_qorqbot_run_claude --settings ' + launch_settings + ' "$@"; }\n'
    )


def agent_shell(launch_settings: str, consent_marker: str, workspace: str, trust_command: str = ":") -> str:
    """The prepared bash agent shell (``bash --rcfile``)."""
    return ('# Generated Qorqut agent shell; keep personal shell setup.\n'
            'if [ -f "$HOME/.bashrc" ]; then . "$HOME/.bashrc"; fi\n'
            + _cli_wrappers(launch_settings, consent_marker, workspace, trust_command))


# zsh (the macOS default) has no --rcfile: an agent terminal starts with ZDOTDIR at .qorqut/zsh (transport/terminals.py).
# These files load the owner's own .zshenv and .zshrc from their usual folder first, then add the wrapper, and leave
# ZDOTDIR as the owner had it so shells started from the agent terminal behave normally.
ZSH_ENV = (
    '# Generated Qorqut agent shell for zsh; loads your own .zshenv.\n'
    '_qorqbot_zdotdir="$ZDOTDIR"\n'
    'ZDOTDIR="${QORQBOT_USER_ZDOTDIR:-$HOME}"\n'
    'if [ -f "$ZDOTDIR/.zshenv" ]; then . "$ZDOTDIR/.zshenv"; fi\n'
    'QORQBOT_USER_ZDOTDIR="$ZDOTDIR"\n'
    'ZDOTDIR="$_qorqbot_zdotdir"\n'
    'unset _qorqbot_zdotdir\n'
)


def agent_zshrc(launch_settings: str, consent_marker: str, workspace: str, trust_command: str = ":") -> str:
    return ('# Generated Qorqut agent shell for zsh; loads your own .zshrc.\n'
            'ZDOTDIR="${QORQBOT_USER_ZDOTDIR:-$HOME}"\n'
            'if [ -f "$ZDOTDIR/.zshrc" ]; then . "$ZDOTDIR/.zshrc"; fi\n'
            'if [ "$ZDOTDIR" = "$HOME" ]; then unset ZDOTDIR; fi\n'
            'unset QORQBOT_USER_ZDOTDIR\n'
            + _cli_wrappers(launch_settings, consent_marker, workspace, trust_command))


def start_parts(data: dict, instructions, skill_files: dict, *, always_skills: bool, inbox_available: bool,
                work_loop: str = "") -> dict:
    """What AGENTS.md carries beyond the workspace text, as ``behavior.workspace.documents`` takes it: the managed rules, the
    startup context, the always-loaded skills and, last, the ``work_loop`` it is given (``agents/role_workflow.py``).

    All of it is composed here, from the configuration being prepared and the skill files about to be written, so a client
    that loads the file has its start text before any hook runs. The startup context is the inbox session note, the
    mandatory context's own text and the fixed briefing pointer; the live briefing (startup inventory, team current work,
    management intake) is not in the file because AGENTS.md must stay byte-identical between preparations (a changed file
    is re-sent in full by the client on resume); it reaches the agent in Qorqut's opening or wake notice
    (``native_chat/compaction.py``, ``native_chat/opener.py``) and through its tools. The first-conversation line and the get-set-up skill are not
    in the file: the start hook delivers them while the owner is new. The skills that are not loaded in full are not
    listed here: each client lists the skills in the agent's skill folders itself."""
    from qorqut_agentic.behavior.instructions import render_skills_from_files
    mandatory = data.get("mandatory_context") or {}
    rules, facts = (mandatory[key] if isinstance(mandatory.get(key), str) else "" for key in ("instructions", "context"))
    skills = render_skills_from_files(instructions, skill_files) if always_skills else ""
    note = data.get("inbox_session_note") if inbox_available else ""
    note = note if isinstance(note, str) else ""
    try:
        pointer = instructions.render("startup-briefing-pointer").strip()
    except KeyError:  # A runtime-instructions snapshot from before this message existed has none.
        pointer = ""
    return {"rules": rules, "skills": skills, "work_loop": work_loop,
            "context": "\n\n".join(filter(None, (note, facts, pointer)))}


def _task_projects(connection, agent_id) -> list[str]:
    """The projects of a session's Tasks and those above them, as its opening message picks them. None, which keeps every
    description, when it has no Task or one of its Tasks has no active project."""
    session = connection.execute("SELECT task_ids_json FROM sessions WHERE id=?", (agent_id,)).fetchone()
    found = set()
    for task_id in json.loads(session["task_ids_json"]) if session else ():
        task = connection.execute("SELECT project_id FROM tasks WHERE id=?", (task_id,)).fetchone()
        chain = lineage(connection, task["project_id"]) if task else []
        if not chain or any(row["archived_at"] for row in chain):
            return []
        found.update(row["id"] for row in chain)
    return sorted(found)


def _shorten_directory(view, instructions, context: str, projects, described) -> tuple[str, str | None]:
    """``(context, complete)``: the context with a one-liner only for the ``described`` projects, and the complete project
    directory to write beside the start files. The context unchanged and None when no project is described or the
    directory in the context cannot be told for certain."""
    if not described:
        return context, None
    try:
        note = instructions.render("workspace-project-index").strip()
    except KeyError:  # A runtime-instructions snapshot from before this message existed keeps the whole directory.
        return context, None
    complete = project_directory(projects, agentic_view=view)
    if complete not in context:
        return context, None
    short = project_directory(projects, agentic_view=view, described=set(described))
    return context.replace(complete, f"{short}\n{note}", 1), complete


def build_projection(resolver, config, *, registration_id: str, endpoint: str, interpreter: str,
                     capture_transcripts: bool = True, checkpoint_protocol: dict | None = None,
                     interpreter_validator: Callable[[str], bool] | None = None,
                     codex_permission_mode: str | None = None,
                     previous_connections=(), described_projects=None) -> Projection:
    if type(capture_transcripts) is not bool:
        raise DomainError("invalid_configuration", "Transcript capture selection must be a boolean")
    data = config.to_dict()
    if codex_permission_mode is None:
        codex_permission_mode = "bypass"
    workspace = Path(data["workspace"])
    terminal = _terminal_mode(resolver)
    registration_path = workspace / ".qorqut/registration.json"
    executable = str(Path(interpreter).absolute())
    from qorqut.installation import helper_launcher
    stable_helper = helper_launcher()
    def helper(module, *arguments):
        return [stable_helper, module, *arguments] if stable_helper else [executable, '-I', '-m', module, *arguments]
    if interpreter_validator is not None and not callable(interpreter_validator):
        raise DomainError("invalid_configuration", "Interpreter validation callback is invalid")
    available = interpreter_validator(executable) if interpreter_validator is not None else Path(executable).is_file()
    if not isinstance(available, bool) or not available:
        raise DomainError("preparation_error", "The installed Python interpreter is unavailable")
    command = _programs.hook_command('claude-code', helper('qorqut.bootstrap.claude_session', '--registration', str(registration_path)))
    header_command = _programs.command(helper('qorqut.bootstrap.mcp_headers', '--registration', str(registration_path)))
    mcp_program = helper('qorqut.bootstrap.mcp_reconnect', '--registration', str(registration_path))
    mcp_launcher_path = workspace / '.qorqut/mcp-bridge'
    mcp_command = _programs.client_command(mcp_program[0], mcp_program[1:], launcher=mcp_launcher_path)
    mcp_launcher = _programs.launcher_text(mcp_program)
    endpoint = service_url(endpoint)
    native = getattr(resolver, "native_connections", None) or {}
    connection_status, extension_connections = {}, {}
    connections = []
    for name in external_connections(resolver, data):
        if name in native:
            # The extension names its managed server; its readiness never reads a secret.
            extension_connections[native[name].server] = native[name]
            connection_status[native[name].server] = native[name].status(resolver.paths, data["agent_id"])
            connections.append(native[name].server)
        else:
            connections.append(name)
    prepared = [name for name in connections if connection_status.get(name, {"prepared": True})["prepared"]]
    # Previously prepared names stay managed so a removed or unavailable
    # connection is cleared; a declared but unprepared name stays foreign.
    previous = set(previous_connections)
    managed_names = {"qorqut", "bazarlyk", *prepared, *previous}
    for connection in extension_connections.values():
        managed_names.update(connection.retires)  # Retire an older prepared server on refresh.
    preserved_servers, preserved_enabled, existing_servers, preserved_codex = _preserved_connections(workspace, managed_names)
    for server, connection in extension_connections.items():
        if connection.require_new_binding and server in prepared and server not in previous and server in existing_servers:
            raise DomainError("projection_conflict", "An existing unmanaged connection requires reconciliation", details={"servers": [server]})
    # Claude and Codex use separate configuration shapes for the same server.
    claude_servers, codex_servers = {}, {}
    extension_files = {}
    for server, connection in extension_connections.items():
        if server in prepared:
            claude_servers[server] = dict(connection.entry(resolver.paths, workspace, data["agent_id"]))
            codex_servers[server] = dict(claude_servers[server])
            if connection.tools:
                codex_servers[server]["enabled_tools"] = list(connection.tools)
            codex_servers[server].pop("type", None)
            claude_servers[server].pop("required", None)
            for helper_name, body in dict(connection.files(resolver.paths, workspace, data["agent_id"])).items():
                extension_files[_contribution_path(helper_name, extension_files)] = bytes(body)
    defaults = {"enableAllProjectMcpServers": False,
        "enabledMcpjsonServers": ["qorqut", *prepared, *preserved_enabled],
        "permissions": tool_permissions(data["tools"])}
    protected = [workspace / "agent.yaml", workspace / "CLAUDE.md", workspace / "AGENTS.md", workspace / ".codex", workspace / ".agents", workspace / ".mcp.json", workspace / ".claude", workspace / ".qorqut", workspace / "PLAN.md", workspace / "notes",
                 resolver.paths.runtime, resolver.paths.context, resolver.paths.operations / "CLAUDE.md"]
    read_roots = []
    code_roots = []
    # Each active project's work/ folder: where working files (builds, images, data, scripts) live, since a project's
    # notes/ holds registered notes only. Codex's sandbox writes only to the roots it is given.
    work_roots = []
    ordubashy = data["role"]["id"] == "ordubashy"
    # A session has no permanent-worker work loop and no inbox loop: its start file leaves both out.
    session = data["role"]["id"] == "session"
    with resolver.database.read() as uow:
        # Always-loaded skills are injected only for the configured Ordubashy.
        from qorqut.management.identity import configured_ordubashy
        always_skills = ordubashy and configured_ordubashy(uow) == data["agent_id"]
        # Every active project; no membership is assumed.
        projects = uow.connection.execute("SELECT * FROM projects WHERE archived_at IS NULL ORDER BY id").fetchall()
        for project in projects:
            code_root = _project_code_root(resolver, project)
            if code_root is not None:
                code_roots.append(code_root)
            folder = project_root(resolver.paths, project)
            work_roots.append(folder / "work")
            protected += [folder / part for part in ("CLAUDE.md", "context", "tasks", "log")]
            read_roots += [folder / part for part in ("context", "analytics", "assets")]
        if session and described_projects is None:
            described_projects = _task_projects(uow.connection, data["agent_id"])
    if session and described_projects:
        protected.append(workspace / PROJECT_INDEX)
    local = {"hooks": {
        "SessionStart": [{"matcher": "startup|resume|clear|compact|fork", "hooks": [{"type": "command", "command": command, "timeout": 240}]}],
        "UserPromptSubmit": [{"hooks": [{"type": "command", "command": command, "timeout": 240}]}]},
        "permissions": {"allow": [f"Edit({_absolute_rule(workspace / 'work')}/**)", *[f"Read({_absolute_rule(path)}/**)" for path in read_roots]],
                        "deny": [f"Edit({_absolute_rule(path)}{('' if path.name.endswith(('.md', '.yaml', '.json')) else '/**')})" for path in protected]
                            + [f"Read({_absolute_rule(resolver.paths.runtime)}/**)", f"Read({_absolute_rule(workspace / '.qorqut')}/credential)"]}}
    if code_roots:
        local["permissions"]["allow"] += [f"Edit({_absolute_rule(path)}/**)" for path in code_roots]
        local["permissions"]["additionalDirectories"] = [str(path) for path in code_roots]
    # No runtime approval prompts. Service authorization remains authoritative.
    local["permissions"]["defaultMode"] = "dontAsk"
    local["permissions"]["allow"] += ["Read", "Glob", "Grep", "WebFetch", "WebSearch"]
    for server in prepared:
        connection = extension_connections.get(server)
        tools = connection.tools if connection and connection.tools else ("*",)
        local["permissions"]["allow"] += ["mcp__" + server + "__" + tool for tool in tools]
    # Claude refuses project-local bypass defaults. The prepared terminal
    # passes a trusted --settings file; local dontAsk also prevents popups
    # when starting outside the prepared terminal. The deny rules above stay:
    # every agent is global now, and the protected paths are service-written.
    local["permissions"]["allow"] += ["Bash", "Edit", "Write", "Agent"]
    local["permissions"]["deny"] += connector_gate_guard(workspace)
    if capture_transcripts:
        snapshot_command = _programs.hook_command(
            'claude-code', helper('qorqut.bootstrap.transcript_snapshot', '--registration', str(registration_path)))
        for event in ("Stop", "SessionEnd"):
            local["hooks"][event] = [{"hooks": [{"type": "command", "command": snapshot_command, "timeout": 3}]}]
    # Claude bounds initial stdio startup separately from per-server tool execution.
    # This setting is agent-folder-local, never a personal/global CLI setting.
    local.setdefault('env', {})['MCP_TIMEOUT'] = '240000'
    from .codex_config import add_activity_hooks, configuration, role_model_default
    model_default = role_model_default(data["role"]["id"])
    # Codex trusts the exact hook definition. Keep release-specific interpreter
    # paths inside the protected prepared helper, not in the hook command: a
    # routine deployment must not invalidate every previously reviewed hook.
    codex_helper = workspace / '.qorqut/codex-hook'
    codex_launcher_command = _programs.launcher_command(codex_helper)
    codex_command = _programs.hook_command('codex', [*codex_launcher_command, 'bootstrap'])
    codex_lifecycle = _programs.hook_command('codex', [*codex_launcher_command, 'lifecycle'])
    codex_config, codex_hooks = configuration(workspace=workspace, endpoint=endpoint,
        header_command=header_command, command=codex_command, snapshot_command=codex_lifecycle, mcp_command=mcp_command,
        protected=protected, read_denied=[resolver.paths.runtime, workspace / ".qorqut/credential"],
        write_roots=[*code_roots, *work_roots], delegate_operations=ordubashy,
        external_servers=codex_servers, preserved_servers=preserved_codex, permission_mode=codex_permission_mode or "scoped",
        model_default=model_default)
    # A standalone stdlib hook avoids loading the full application on every action.
    activity_script = str(workspace / '.qorqut/activity-hook.py')
    for runtime, hooks in (('claude-code',local['hooks']),('codex',codex_hooks)):
        activity_command = _programs.hook_command(
            runtime, [executable,'-I',activity_script,'--registration',str(registration_path),'--runtime',runtime])
        if stable_helper:
            activity_command = _programs.hook_command(
                runtime, helper('qorqut.bootstrap.activity_hook', '--registration', str(registration_path), '--runtime', runtime))
        if runtime == 'codex':
            activity_command = _programs.hook_command('codex', [*codex_launcher_command, 'activity'])
        add_activity_hooks(hooks, activity_command, runtime)
        if runtime == 'claude-code':
            # Longer than the gate's own request timeout: Claude Code lets a call continue when a hook times out.
            hooks['PreToolUse'].append({'matcher': 'mcp__claude_ai_.*', 'hooks': [
                {'type': 'command', 'command': activity_command + ' --connector-gate', 'timeout': 30}]})
            # The skill-read gate: a Qorqut tool a listed, unread skill names is refused until that skill is read. It
            # fails open, and a timed-out hook lets the call continue too, so a fault never locks an agent out.
            hooks['PreToolUse'].append({'matcher': 'mcp__qorqut__.*', 'hooks': [
                {'type': 'command', 'command': activity_command + ' --skill-gate', 'timeout': 5}]})
            hooks['PostToolUse'].append({'matcher': 'Skill', 'hooks': [
                {'type': 'command', 'command': activity_command + ' --skill-gate', 'timeout': 5}]})
    # The main hook composes skills and runtime rules before contextual data.
    profile = {key: data[key] for key in ("schema_version", "agent_id", "profile_revision", "name", "display_name", "status", "runtime", "role", "scope", "assignment_brief", "plugins", "tool_policy", "presentation", "created_at")}
    profile["generated"] = True
    from qorqut.agentic.text import render
    from qorqut_agentic.behavior.workspace import documents
    view = resolver.require_agentic_view()
    software_boundary = render(view, "host", "app/qorqut/agentic/assets/software-ownership.md")
    if not software_boundary.strip():
        raise DomainError("agentic_resource_unavailable", "Managed software ownership guidance is empty")
    inbox_available = (not session and
                       any(tool['canonical_operation'] == 'inbox_list' and tool['available'] for tool in data['tools']))
    # The skill files are read before AGENTS.md is composed: it carries the always-loaded skills and their discovery list.
    originals = {}
    skill_files, selected = skill_projection(resolver, data, originals=originals)
    from qorqut_agentic.behavior.instructions import ALWAYS_SKILLS, SKILL_ROOTS
    start_skill_files = dict(skill_files)
    for name in ALWAYS_SKILLS:
        if name in originals and "SKILL.md" in originals[name]:
            for root in SKILL_ROOTS.values():
                start_skill_files[f"{root}/{name}/SKILL.md"] = originals[name]["SKILL.md"]
    instructions = view.runtime_instructions()
    parts = start_parts(data, instructions, start_skill_files, always_skills=always_skills, inbox_available=inbox_available,
                        work_loop=role_workflow.work_loop(view, ordubashy=ordubashy, session=session))
    project_index = None
    if session:
        parts["context"], project_index = _shorten_directory(
            view, instructions, parts["context"], [dict(project) for project in projects], described_projects)
    instruction_documents = documents(instructions,
        display_name=data["display_name"], agent_id=data["agent_id"], software_boundary=software_boundary,
        extension_orientations=[connection.orientation(server in prepared, ordubashy, agentic_view=view)
                               for server, connection in extension_connections.items()],
        ordubashy=ordubashy, code_roots=code_roots, delegate_operations=ordubashy,
        inbox_available=inbox_available, session=session,
        # Claude Code shows a session these folders itself, from ``additionalDirectories`` above.
        paths_listed=session and data["runtime"] == "claude-code",
        guidance="".join(connection.guidance(agentic_view=view)
                         for server, connection in extension_connections.items() if server in prepared),
        **parts)
    codex_targets = {
        'bootstrap': [executable, '-I', '-m', 'qorqut.bootstrap.claude_session',
                      '--registration', str(registration_path), '--runtime', 'codex'],
        'lifecycle': [executable, '-I', '-m', 'qorqut.bootstrap.codex_session',
                      '--registration', str(registration_path)],
        'activity': [executable, '-I', activity_script, '--registration', str(registration_path), '--runtime', 'codex'],
    }
    if stable_helper:
        codex_targets = {mode: helper(module, '--registration', str(registration_path), *extra)
            for mode, module, extra in (
                ('bootstrap', 'qorqut.bootstrap.claude_session', ('--runtime', 'codex')),
                ('lifecycle', 'qorqut.bootstrap.codex_session', ()),
                ('activity', 'qorqut.bootstrap.activity_hook', ('--runtime', 'codex')))}
    codex_launcher = _programs.mode_launcher(
        codex_targets, header="# Generated by trusted agent preparation. No model or watcher starts during preparation.\n")
    registration_document = {"operational_intake_enabled": always_skills}
    # The stop hook's dirty-turn watermark ignores these exposed read tools.
    kinds = {entry.name: entry.effect_kind for entry in resolver.registry.entries()}
    read_operations = sorted({name for tool in data["tools"] if tool["available"]
        and kinds.get(tool["canonical_operation"]) == "read"
        for name in (tool["canonical_operation"], *tool["exposed_aliases"])})
    files = {
        runtime_instructions.HELPER: Path(runtime_instructions.__file__).read_bytes(),
        '.qorqut/mcp-bridge': mcp_launcher.encode(),
        '.qorqut/codex-hook': codex_launcher.encode(),
        '.qorqut/activity-hook.py': Path(__file__).with_name('activity_hook.py').read_bytes(),
        '.qorqut/agentic': _programs.launcher_text(helper(
            'qorqut.agentic.client', '--registration', str(registration_path))).encode(),
        "agent.yaml": yaml.safe_dump(profile, sort_keys=False, allow_unicode=False).encode(),
        "CLAUDE.md": instruction_documents['CLAUDE.md'],
        "AGENTS.md": instruction_documents['AGENTS.md'],
        ".codex/config.toml": codex_config,
        ".codex/hooks.json": _bytes({"hooks": codex_hooks}),
        ".mcp.json": _bytes({"mcpServers": {**preserved_servers,
            "qorqut": {"type": "stdio", "command": mcp_command[0], "args": mcp_command[1:], "timeout": 240000},
            **claude_servers}}),
        ".claude/settings.json": _bytes(defaults), ".claude/settings.local.json": _bytes(local),
        ".qorqut/registration.json": _bytes({**registration_document, "schema_version": 1,
            "registration_id": registration_id, "agent_id": data["agent_id"], "workspace": str(workspace),
            "service_url": endpoint, "credential_file": ".qorqut/credential",
            "capture_transcripts": capture_transcripts,
            "checkpoint_protocol": dict(checkpoint_protocol or {}),
            "read_operations": read_operations,
            **extension_registration(resolver, data["agent_id"]),
            **({"runtime_mode": "terminal"} if terminal else {})}),
    }
    # Claude Code's own memory and the connectors of the owner's Claude account are off for every agent: the file is passed
    # with ``--settings`` at each launch, which outranks the owner's own Claude settings for that launch only and changes
    # none of them.
    from qorqut.managed_runtime.clients import CLAUDE_CONNECTORS_SETTING, CLAUDE_MEMORY_SETTING, claude_compaction_setting
    claude_permissions = {"defaultMode": "bypassPermissions",
                          "deny": [*DENIED_CLAUDE_TOOLS, *(ORDUBASHY_DENIED_CLAUDE_TOOLS if ordubashy else ())]}
    files[".qorqut/claude-launch-settings.json"] = _bytes({"permissions": claude_permissions, **CLAUDE_MEMORY_SETTING,
                                                           **CLAUDE_CONNECTORS_SETTING,
                                                           **claude_compaction_setting(ordubashy=ordubashy)})
    if terminal:
        # The prepared shell exists only while terminals are the mode, so a managed projection (and its hash) is untouched.
        from qorqut.agent_trust import marker_path
        launch_settings = _programs.quote(str(workspace / ".qorqut/claude-launch-settings.json"))
        consent_marker = _programs.quote(str(marker_path(resolver.paths.runtime)))
        trust_command = _programs.command((
            executable, "-I", "-m", "qorqut.agent_trust", "ensure", "--runtime", str(resolver.paths.runtime), "--folder", str(workspace)))
        workspace_root = _programs.quote(str(workspace))
        files[".qorqut/agent-shell.bash"] = agent_shell(launch_settings, consent_marker, workspace_root, trust_command).encode()
        files[".qorqut/zsh/.zshenv"] = ZSH_ENV.encode()
        files[".qorqut/zsh/.zshrc"] = agent_zshrc(launch_settings, consent_marker, workspace_root, trust_command).encode()
    for name in extension_files:
        if name in files:
            raise DomainError("invalid_configuration", "An extension helper duplicates a generated file")
    files.update(extension_files)
    files.update(skill_files)
    if project_index:
        files[PROJECT_INDEX] = (project_index + "\n").encode()
    # Codex reads at most this many bytes of AGENTS.md (the launcher passes the limit, managed_runtime/clients.py); a longer
    # file would be cut without a word, so the agent is not prepared with one.
    from qorqut.managed_runtime.clients import CODEX_PROJECT_DOC_MAX_BYTES
    if len(files["AGENTS.md"]) > CODEX_PROJECT_DOC_MAX_BYTES:
        raise DomainError("preparation_error",
                          f"AGENTS.md would be {len(files['AGENTS.md']):,} bytes, more than the {CODEX_PROJECT_DOC_MAX_BYTES:,} bytes "
                          "Codex reads from it. Shorten the rules, context or skills this agent is given.",
                          details={"bytes": len(files["AGENTS.md"]), "limit": CODEX_PROJECT_DOC_MAX_BYTES})
    from .browser import SKILL_NAME
    if data["role"]["id"] == ORDUBASHY_ROLE and SKILL_NAME in selected:
        # A native command, discovered only inside the selected skill. Runtime
        # target configuration is operator-owned and survives re-preparation.
        script = ("from qorqut.bootstrap.browser import main; raise SystemExit(main(" + repr(str(workspace)) + "))")
        files[".qorqut/browser"] = _programs.launcher_text(
            [executable, "-I", "-c", script], forward_arguments=True).encode()
        if stable_helper:
            files['.qorqut/browser'] = _programs.launcher_text(helper(
                'qorqut.bootstrap.browser_entry', '--workspace', str(workspace)), forward_arguments=True).encode()
    metadata = {"schema_version": 1, "helper_runtime":{"executable":stable_helper or executable,"stable":bool(stable_helper)}, "codex_permission_mode": codex_permission_mode or "scoped",
                "native_guidance_digest": data["native_guidance_digest"],
                "project_code_roots": [str(path) for path in code_roots],
                "files": {name: content_hash(body) for name, body in sorted(files.items())},
                "selected_skills": selected,
                "external_connections": connections,
                "prepared_connections": prepared,
                "connection_status": connection_status,
                "artifact_refs": {"role": data["role"], "plugins": [{key: item[key] for key in ("id", "version", "digest")} for item in data["plugins"]]},
                "settings_digest": files_digest({name: body for name, body in files.items() if name in {".mcp.json", ".claude/settings.json", ".claude/settings.local.json"}}),
                "skills_digest": files_digest({name: body for name, body in files.items() if name.startswith(".claude/skills/")}),
                "tool_configuration_version": TOOL_CONFIGURATION_VERSION,
                "tool_configuration": tool_fingerprint(data["tools"])}
    if session:  # The next preparation keeps this choice.
        metadata["described_projects"] = sorted(described_projects) if project_index else []
    if resolver.native_guidance_digest(data) != data["native_guidance_digest"]:
        raise DomainError("agentic_revision_conflict", "Managed native guidance changed during projection", retryable=True)
    resolver.check_agentic_revision(data["agentic_catalog_revision"])
    return Projection(files, metadata)


def inspect_projection(workspace: Path, projection: dict, *, runtime="claude-code") -> list[str]:
    drift = []
    expected = projection.get("files", {})
    for name, digest in expected.items():
        if file_runtime(name) not in (None, runtime):
            continue
        path = workspace / relative_path(name)
        if (path_has_symlink(path) or not path.is_file() or content_hash(safe_io.read_bytes(path)) != digest
                or name == ".qorqut/agentic" and not _private_files.mode_of(path.stat()) & 0o100):
            drift.append(name)
    skill_directory = ".agents/skills" if runtime == "codex" else ".claude/skills"
    skills = workspace / skill_directory
    if path_has_symlink(skills):
        drift.append(skill_directory)
    elif skills.exists():
        for path in managed_skill_directories(workspace, runtime=runtime):
            if path.is_symlink() or not path.is_dir():
                drift.append(str(path.relative_to(workspace)))
                continue
            for child in sorted(path.rglob("*")):
                if (child.is_file() or child.is_symlink()) and child.relative_to(workspace).as_posix() not in expected:
                    drift.append(child.relative_to(workspace).as_posix())
            if path.name not in projection.get("selected_skills", {}) and not core_generated_skill(path.name):
                drift.append(path.relative_to(workspace).as_posix())
    return sorted(set(drift))


def connector_gate_guard(workspace: Path) -> list[str]:
    """Keep an agent from editing away its own approval hook. Every terminal open also rewrites these files."""
    files = (workspace / ".claude/settings.json", workspace / ".claude/settings.local.json", workspace / ".qorqut/activity-hook.py")
    return [*(f"Edit({_absolute_rule(path)})" for path in files), "Bash(*.claude/settings*)", "Bash(*.qorqut/activity-hook*)"]


def _write_file(path: Path, data: bytes, *, private=False, executable=False) -> bool:
    if path_has_symlink(path):
        raise DomainError("projection_conflict", "Generated projection cannot follow symlinks")
    return safe_io.atomic_write(path, data, mode=0o700 if executable else 0o600 if private else 0o644,
                                enforce_mode=private or executable)


class _WorkspaceTransaction:
    """Track workspace file and directory mutations so a failed preparation restores the previous state."""

    def __init__(self, workspace: Path) -> None:
        self.workspace = workspace
        self.changed: list[tuple[Path, bytes | None, int | None, str | None]] = []
        self.created_dirs: list[Path] = []
        self._seen_dirs: set[Path] = set()

    def _note_missing_dirs(self, target: Path) -> None:
        missing = []
        current = target
        while not (current.exists() or current.is_symlink()):
            missing.append(current)
            if current == self.workspace or current.parent == current:
                break
            current = current.parent
        for folder in reversed(missing):
            if folder not in self._seen_dirs:
                self._seen_dirs.add(folder)
                self.created_dirs.append(folder)

    def mkdir(self, path: Path) -> None:
        self._note_missing_dirs(path)
        safe_io.mkdir(path)

    def write(self, path: Path, data: bytes, *, private: bool = False, executable: bool = False) -> None:
        if path_has_symlink(path):
            raise DomainError("projection_conflict", "Generated projection cannot follow symlinks")
        original, original_mode = self._snapshot(path)
        self._note_missing_dirs(path.parent)
        entry = (path, original, original_mode, hashlib.sha256(data).hexdigest())
        # Record before writing so a failure after rename (e.g. fsync) still rolls back;
        # drop when atomic_write sees identical bytes and mode.
        self.changed.append(entry)
        if not _write_file(path, data, private=private, executable=executable):
            self.changed.pop()

    def unlink(self, path: Path) -> None:
        if path_has_symlink(path) or not path.exists():
            return
        original, original_mode = self._snapshot(path)
        safe_io.unlink(path, missing_ok=True)
        if original is not None:
            self.changed.append((path, original, original_mode, None))

    @staticmethod
    def _snapshot(path: Path) -> tuple[bytes | None, int | None]:
        if not path.exists():
            return None, None
        return safe_io.read_bytes(path), _private_files.mode_of(path.stat(), mask=0o7777)

    def rollback(self) -> None:
        """Restore modified or removed files newest-first, then remove empty directories we created."""
        for path, original, original_mode, written in reversed(self.changed):
            if written is None:
                if not path.exists():
                    safe_io.atomic_write(path, original, mode=original_mode, expected_hash=None, enforce_mode=True)
            elif safe_io.file_hash(path) == written:
                if original is None:
                    safe_io.unlink(path, expected_hash=written, missing_ok=True)
                else:
                    safe_io.atomic_write(path, original, mode=original_mode, expected_hash=written, enforce_mode=True)
        for folder in reversed(self.created_dirs):
            if folder.is_dir() and not path_has_symlink(folder) and not any(folder.iterdir()):
                safe_io.remove_empty_tree(folder)


def prepare_agent(resolver, principal: Principal, *, endpoint: str, versions: dict | None = None,
                         interpreter: str | None = None, migrate_legacy: bool = False,
                         capture_transcripts: bool = True,
                         interpreter_validator: Callable[[str], bool] | None = None,
                         codex_permission_mode: str | None = None) -> dict:
    """Trusted backend preparation; call only for an already approved profile."""
    from qorqut_operations.storage.admission import InstallationRecoveryLock
    with preparation_lock(resolver.paths, principal.id), InstallationRecoveryLock(resolver.locks.recovery).writer():
        return _prepare_agent_locked(resolver, principal, endpoint=endpoint, versions=versions, interpreter=interpreter,
            migrate_legacy=migrate_legacy, capture_transcripts=capture_transcripts, interpreter_validator=interpreter_validator,
            codex_permission_mode=codex_permission_mode)


def _prepare_agent_locked(resolver, principal: Principal, *, endpoint: str, versions: dict | None = None,
                         interpreter: str | None = None, migrate_legacy: bool = False,
                         capture_transcripts: bool = True,
                         interpreter_validator: Callable[[str], bool] | None = None,
                         codex_permission_mode: str | None = None) -> dict:
    from qorqut_operations.application import Application
    # Release code may live outside the service's virtual environment. Preserve
    # the interpreter path (including its venv symlink), not its resolved binary.
    interpreter = interpreter if interpreter is not None else sys.executable
    versions = installed_versions() if versions is None else versions
    reports = {runtime: runtime_compatibility(runtime, versions.get(runtime, "")) for runtime in RUNTIMES}
    compatibility = {"supported": any(report["supported"] for report in reports.values()),
                     "runtimes": reports}
    if not compatibility["supported"]:
        raise DomainError("unsupported_runtime", "No installed agent CLI meets the supported preparation baseline", details=compatibility)
    config = resolver.resolve_agent_config(principal)
    data = config.to_dict()
    if data["role"]["id"] not in SUPPORTED_GLOBAL_ROLES:
        raise DomainError("unsupported_role", "Only the supported global roles operate; this profile may be read or deactivated but not prepared")
    workspace = Path(data["workspace"])
    if any(path_has_symlink(workspace / path) for path in (".claude", ".claude/skills", ".codex", ".agents", ".agents/skills", ".qorqut", "notes", "work")):
        raise DomainError("projection_conflict", "Prepared project directories cannot follow symlinks")
    with resolver.database.read() as uow:
        Application.ensure_writes_open(uow)
        existing = uow.repository("machine_registrations").list(filters={"workspace": str(workspace)}, limit=2)
    registration = existing[0] if existing else None
    if registration and registration["principal_id"] != principal.id:
        raise DomainError("registration_conflict", "Prepared folder is already bound to a different principal")
    old = registration["projection_json"] if registration else {}
    if codex_permission_mode is None:
        codex_permission_mode = old.get("codex_permission_mode", "bypass")
    if codex_permission_mode not in {"scoped", "bypass"}:
        raise DomainError("validation_error", "Codex permission mode must be scoped or bypass")
    unmanaged = []
    for path in managed_skill_directories(workspace):
        if path.name not in old.get("selected_skills", {}) and not core_generated_skill(path.name):
            unmanaged.append(path.name)
    if unmanaged:
        raise DomainError("projection_conflict", "Unknown manually added skills at Qorqut-managed names require reconciliation", details={"skills": unmanaged})
    if not registration and not migrate_legacy:
        for path in (workspace / ".claude/settings.json", workspace / ".claude/settings.local.json", workspace / ".mcp.json", workspace / ".codex/config.toml", workspace / ".codex/hooks.json", workspace / "AGENTS.md"):
            if path.exists():
                raise DomainError("projection_conflict", "Existing project configuration needs an explicit migration preview")
    registration_id = registration["id"] if registration else new_id()
    instance_guidance = seed_instance_guidance(resolver, data)
    projection = build_projection(resolver, config, registration_id=registration_id, endpoint=endpoint,
        interpreter=interpreter, capture_transcripts=capture_transcripts,
        checkpoint_protocol=checkpoint_protocols(reports),
        interpreter_validator=interpreter_validator, codex_permission_mode=codex_permission_mode,
        previous_connections=old.get("prepared_connections", old.get("external_connections", [])),
        # Chosen at a session's first preparation and kept: a changed start file is sent again in full.
        described_projects=old.get("described_projects", []) if registration else None)
    if registration and not migrate_legacy:
        for name in projection.files:
            if file_runtime(name) == "codex" and name not in old.get("files", {}) and (workspace / name).exists():
                raise DomainError("projection_conflict", "Existing Codex files need explicit migration before Qorqut can manage them")
    credential_id = registration["credential_id"] if registration else None
    previous_credential_id = credential_id
    token = None
    if registration and credential_id:
        with resolver.database.read() as uow:
            credential = uow.repository("credentials").get(credential_id)
        if credential and credential["principal_id"] != principal.id:
            raise DomainError("registration_conflict", "Prepared credential belongs to a different principal")
        try:
            token = auth_headers({"workspace": str(workspace), "credential_file": ".qorqut/credential"})["Authorization"][7:]
        except DomainError:
            token = None
        if (not credential or credential["revoked_at"] or credential["expires_at"] and credential["expires_at"] <= utc_now()
            or token is None or hashlib.sha256(token.encode()).hexdigest() != credential["token_hash"]):
            token = None
    new_credential = token is None
    if new_credential:
        token, credential_id = secrets.token_urlsafe(48), new_id()
    staged = _WorkspaceTransaction(workspace)
    try:
        staged.mkdir(workspace)
        for directory in ("notes", "work", ".qorqut/delivery"):
            staged.mkdir(workspace / directory)
        for name in old.get("files", {}):
            if name not in projection.files and (name in (".qorqut/browser", PROJECT_INDEX) or name in SHELL_FILES
                                                 or managed_skill_file(name) or managed_integration_file(name)):
                target = workspace / relative_path(name)
                if target.is_symlink():
                    raise DomainError("projection_conflict", "Managed skill was replaced with a symlink")
                staged.unlink(target)
        for path in managed_skill_directories(workspace):
            if path.name in old.get("selected_skills", {}) and path.name not in projection.metadata["selected_skills"]:
                safe_io.remove_empty_tree(path)
        for name, body in projection.files.items():
            staged.write(workspace / name, body, private=name.startswith(".qorqut/") or name == ".claude/settings.local.json",
                         executable=name == ".qorqut/agentic")
        for name in RETIRED_START_FILES:
            if not path_has_symlink(workspace / name):
                staged.unlink(workspace / name)
        for name in RETIRED_SKILL_FILES:
            folder = workspace / name.rpartition("/")[0]
            if name in old.get("files", {}) and not path_has_symlink(workspace / name):
                staged.unlink(workspace / name)
                if folder.is_dir() and not path_has_symlink(folder) and not any(folder.iterdir()):
                    safe_io.remove_empty_tree(folder)
        staged.write(workspace / ".qorqut/credential", (token + "\n").encode(), private=True)
        ignore = workspace / ".gitignore"
        try:
            previous = safe_io.read_bytes(ignore).decode()
        except FileNotFoundError:
            previous = ""
        entries = [".qorqut/", ".mcp.json", ".claude/settings.local.json", ".claude/skills/", ".codex/", ".agents/skills/", "transcripts/"]
        new = previous.rstrip() + "\n" + "\n".join(entry for entry in entries if entry not in previous.splitlines()) + "\n"
        staged.write(ignore, new.lstrip("\n").encode())
        # Commit credential rotation and registration together after files are staged so a busy
        # storage refusal or revision conflict leaves neither half-written files nor DB changes.
        with resolver.database.transaction() as uow:
            Application.ensure_writes_open(uow)
            resolver.check_agentic_revision(data["agentic_catalog_revision"])
            current, _ = resolver.profile(principal, connection=uow.connection)
            if current.revision != data["profile_revision"]:
                raise DomainError("revision_conflict", "Profile changed during preparation; prepare the current revision")
            if new_credential:
                uow.repository("credentials").insert({"id": credential_id, "principal_id": principal.id,
                    "token_hash": hashlib.sha256(token.encode()).hexdigest(), "metadata_json": {"registration_id": registration_id}})
                if previous_credential_id:
                    previous_credential = uow.repository("credentials").get(previous_credential_id)
                    if previous_credential and not previous_credential["revoked_at"]:
                        uow.repository("credentials").update(previous_credential_id, {"revoked_at": utc_now()},
                                                             expected_revision=previous_credential["revision"])
            values = {"principal_id": principal.id, "workspace": str(workspace), "service_url": service_url(endpoint),
                      "credential_id": credential_id, "profile_revision": current.revision,
                      "settings_digest": projection.metadata["settings_digest"], "skills_digest": projection.metadata["skills_digest"],
                      "projection_json": projection.metadata, "compatibility_json": compatibility}
            repository = uow.repository("machine_registrations")
            if registration:
                repository.update(registration_id, values, expected_revision=registration["revision"])
            else:
                repository.insert({"id": registration_id, **values})
    except BaseException:
        staged.rollback()
        raise
    result = resolver.resolve_agent_config(principal)
    return {"agent_id": principal.id, "profile_revision": data["profile_revision"], "effective_config_id": result.effective_config_id,
            "workspace": str(workspace), "connection_status": projection.metadata["connection_status"],
            "instance_guidance": instance_guidance, **result.to_dict()["preparation"]}


def prepare_claude_agent(resolver, principal, *, claude_version, **kwargs):
    """Compatibility entry point for existing callers and pinned installations."""
    if not compatibility_report(claude_version)["supported"]:
        raise DomainError("unsupported_claude", "Installed Claude Code lacks the supported preparation baseline")
    return prepare_agent(resolver, principal, versions={"claude-code": claude_version}, **kwargs)
