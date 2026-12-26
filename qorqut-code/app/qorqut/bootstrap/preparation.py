"""Generate CLI integration from one registered agent and pinned artifact set."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import re
import secrets
import subprocess
import sys
import tomllib
from typing import Any, Callable

import yaml

from qorqut import agent_cli_install
from qorqut.agents import cleanup_workflow, role_workflow
from qorqut.agents.context import project_directory
from qorqut.agents.roles import ORDUBASHY_ROLE, SUPPORTED_GLOBAL_ROLES
from qorqut.catalog.packages import content_hash, files_digest, relative_path
from qorqut.composition.locations import project_code, project_root
from qorqut_agentic.behavior import instructions as runtime_instructions
from qorqut_operations.contracts import DomainError, Principal, new_id, utc_now
from qorqut_operations.projects.hierarchy import lineage
from qorqut_operations.storage import safe_io
from qorqut_system import private_files as _private_files, programs as _programs

from . import email_guidance
from .client import auth_headers, path_has_symlink, service_url
from .codex_config import add_activity_hooks, command_hook, configuration, role_model_default
from .tool_permissions import (VERSION as TOOL_CONFIGURATION_VERSION, fingerprint as tool_fingerprint,
                               permissions as tool_permissions, preparation_lock)

# The installer's minimums: what the setup screen calls Ready is what preparation accepts.
MINIMUM_CLAUDE_VERSION = agent_cli_install.MINIMUM_VERSIONS["claude"]
MINIMUM_CODEX_VERSION = agent_cli_install.MINIMUM_VERSIONS["codex"]
RUNTIMES = ("claude-code", "codex")
_CLIENTS = (("claude-code", "claude"), ("codex", "codex"))
INTEGRATION_DIRECTORY = ".qorqut/integrations"
DENIED_CLAUDE_TOOLS = ("AskUserQuestion", "Workflow", "Agent(claude)", "Agent(Explore)", "Agent(Plan)",
                       "Agent(statusline-setup)")
ORDUBASHY_DENIED_CLAUDE_TOOLS = ("ListAgents", "ReportFindings", "ScheduleWakeup")
# Written by earlier versions; removed at the next preparation so that nothing reads them as current rules.
RETIRED_START_FILES = (".qorqut/startup-instructions.md", ".qorqut/startup-context.md", ".qorqut/startup-skills.md",
                       ".qorqut/always-skills.py")
RETIRED_SKILL = "role"
RETIRED_SKILL_FILES = tuple(f"{root}/{RETIRED_SKILL}/SKILL.md" for root in (".claude/skills", ".agents/skills"))
# Every project's description, for a session whose start files carry only those of its Tasks' projects.
PROJECT_INDEX = "PROJECTS.md"
SHELL_FILES = (".qorqut/agent-shell.bash", ".qorqut/zsh/.zshenv", ".qorqut/zsh/.zshrc")


def _report(runtime: str, version: str) -> dict:
    if runtime == "claude-code":
        pattern, minimum = (r"(?:Claude Code\s+)?(\d+)\.(\d+)\.(\d+)(?: \(Claude Code\))?", MINIMUM_CLAUDE_VERSION)
        features = ["http_mcp_headers_helper", "project_skills", "session_start_context", "prompt_guard",
                    "reload_skills", "stop_hook_correction"]
    else:
        pattern, minimum = r"codex-cli (\d+)\.(\d+)\.(\d+)", MINIMUM_CODEX_VERSION
        features = ["http_mcp_headers_helper", "project_skills", "hooks", "session_queue"]
    match = re.fullmatch(pattern, version.strip())
    return {"supported": bool(match) and tuple(map(int, match.groups())) >= minimum, "version": version,
            "minimum_version": ".".join(map(str, minimum)), "required_features": features,
            "verification": "version_and_generated_contract", "live_session_observed": False}


def compatibility_report(version: str) -> dict:
    return _report("claude-code", version)


def runtime_compatibility(runtime: str, version: str) -> dict:
    if runtime not in RUNTIMES:
        raise DomainError("unsupported_runtime", "Unsupported agent CLI")
    return _report(runtime, version)


def _agent_cli(provider: str) -> str:
    """The CLI a managed session would start, else the bare name."""
    from qorqut import agent_cli_launch
    return agent_cli_launch.locate(provider) or provider


def checkpoint_protocols(reports: dict) -> dict:
    from .features import checkpoint_supported
    return {runtime: 1 if reports[runtime]["supported"] and checkpoint_supported(_agent_cli(provider)) else 0
            for runtime, provider in _CLIENTS}


def installed_versions() -> dict[str, str]:
    versions = {}
    for runtime, provider in _CLIENTS:
        try:
            versions[runtime] = subprocess.run([_agent_cli(provider), "--version"], check=True, capture_output=True,
                                               text=True, timeout=10).stdout.strip()
        except (OSError, subprocess.SubprocessError):
            versions[runtime] = ""
    return versions


def file_runtime(name: str) -> str | None:
    """None: both clients use the file."""
    if name in {"CLAUDE.md", ".mcp.json"} or name.startswith(".claude/"):
        return "claude-code"
    if name == ".qorqut/codex-hook" or name.startswith((".codex/", ".agents/")):
        return "codex"
    return None


def managed_skill_directories(workspace: Path, *, runtime=None):
    for directory in (".claude/skills", ".agents/skills"):
        root = workspace / directory
        if runtime in (None, file_runtime(directory + "/")) and root.exists():
            yield from sorted(path for path in root.iterdir() if path.name.startswith("qorqut-"))


def managed_skill_file(name: str) -> bool:
    return name == runtime_instructions.SNAPSHOT or name.startswith(
        (".claude/skills/qorqut-", ".agents/skills/qorqut-",
         *(directory + "/" for directory in cleanup_workflow.SKILL_DIRECTORIES)))


def managed_integration_file(name: str) -> bool:
    return name.startswith(INTEGRATION_DIRECTORY + "/")


def external_connections(resolver, data) -> list[str]:
    """What the role declares (all must come from installed extensions) plus what extensions serve to the role."""
    manifest = resolver.catalog.get("role", data["role"]).manifest
    declared = set(manifest.get("external_connections", []) or [])
    available = getattr(resolver, "native_connections", None) or {}
    if unknown := sorted(declared - set(available)):
        raise DomainError("invalid_configuration", "Unknown external connection: " + ", ".join(unknown))
    return sorted(declared | {name for name, connection in available.items() if manifest.get("id") in connection.roles})


def extension_registration(resolver, agent_id) -> dict:
    """What the activity hook needs for extension hooks; empty when no extension is in effect."""
    from qorqut import extension_hooks
    entries = extension_hooks.entries_for(getattr(resolver, "extensions", None), agent_id)
    watched = extension_hooks.watched_tools(entries)
    found = {"extension_watched_tools": watched} if watched else {}
    if extension_hooks.needs_owner_turn(entries):
        found["extension_owner_turn"] = True
    return found


def _contribution_path(name, owned) -> str:
    parts = name.split("/") if isinstance(name, str) else ()
    if (not name.startswith(INTEGRATION_DIRECTORY + "/") or name.endswith("/")
            or any(part in {"", ".", ".."} for part in parts) or "\0" in name or name in owned):
        raise DomainError("invalid_configuration",
                          "An extension helper path must be unique and stay under the managed integration directory")
    return name


def _section(path: Path, parse, key):
    try:
        document = parse(safe_io.read_bytes(path))
    except (OSError, ValueError, DomainError):
        return None
    return document.get(key) if isinstance(document, dict) else None


def _preserved_connections(workspace: Path, managed: set[str]):
    """Foreign ``(Claude servers, enabled names, every found server name, Codex servers)`` to keep."""
    claude = _section(workspace / ".mcp.json", json.loads, "mcpServers")
    enabled = _section(workspace / ".claude/settings.json", json.loads, "enabledMcpjsonServers")
    codex = _section(workspace / ".codex/config.toml", lambda raw: tomllib.loads(raw.decode()), "mcp_servers")
    claude, codex = (found if isinstance(found, dict) else {} for found in (claude, codex))

    def foreign(servers):
        return {name: entry for name, entry in servers.items() if name not in managed}
    enabled = enabled if isinstance(enabled, list) else []
    return (foreign(claude), [name for name in enabled if isinstance(name, str) and name not in managed],
            {*claude, *codex}, foreign(codex))


def _json_bytes(value: Any) -> bytes:
    return (json.dumps(value, indent=2, sort_keys=True, ensure_ascii=True) + "\n").encode()


def _absolute_rule(path: Path) -> str:
    """Claude Code's spelling of an absolute path rule on this system."""
    return _programs.rule_path(path)


@dataclass(frozen=True)
class Projection:
    files: dict[str, bytes]
    metadata: dict


def _project_code_root(resolver, project) -> Path | None:
    code = project_code(resolver.paths, project)
    if path_has_symlink(code) or (code.exists() and not code.is_dir()):
        raise DomainError("preparation_error",
                          "Project code directory must be a local directory inside its registered workspace")
    return code if code.exists() else None


def skill_projection(resolver, data, originals=None) -> tuple[dict, dict]:
    """``(managed skill files for both CLIs, {skill: materialization hash})``."""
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
            raise DomainError("agentic_revision_conflict", "Managed skills changed after configuration resolution",
                              retryable=True)
        files[runtime_instructions.SNAPSHOT] = view.runtime_instructions().bytes()
        return files, selected

    files, selected = view.consistent(read, revision=data["agentic_catalog_revision"])
    from . import qorqbot_guide
    return {**files, **qorqbot_guide.skill_files()}, selected


def core_generated_skill(name: str) -> bool:
    from . import qorqbot_guide
    return name == qorqbot_guide.SKILL_NAME


def seed_instance_guidance(resolver, data) -> dict:
    """Validate the imported mail guide; preparation never seeds a second copy."""
    validated = {}
    view = resolver.require_agentic_view()
    for grant in data["plugins"]:
        if grant["id"] != email_guidance.PLUGIN_ID:
            continue
        root = email_guidance.home(resolver.paths, agentic_view=view)
        for name in sorted(email_guidance.GUIDE_FILES):
            relative = "guidance/email/" + name
            resource = view.layer.catalog.read_resource("imported-email-management", relative,
                                                        selection=data["agentic_selection"])
            if (resource["encoding"] != "utf-8"
                    or resource["root_path"] != "plugins/imported-email-management/" + relative):
                raise DomainError("agentic_resource_unavailable", "Imported email guide is invalid")
        validated[grant["id"]] = {"path": str(root), "seeded": False, "source": "agentic"}
    resolver.check_agentic_revision(data["agentic_catalog_revision"])
    return validated


def _terminal_mode(resolver) -> bool:
    from qorqut.managed_runtime import mode  # here so that managed preparation never loads the terminal side
    return mode.is_terminal(getattr(resolver, "paths", None))


# Valid in bash and zsh; every value is already shell-quoted. The options apply only when the shell is physically in the
# workspace root; the trailing x keeps a path's trailing newlines; ``builtin`` skips the owner's own cd and pwd.
_WRAPPERS = """unalias claude 2>/dev/null || true
_qorqbot_in_agent_root() { local here root; case %(workspace)s in /*) ;; *) return 1 ;; esac; \
here=$(builtin pwd -P 2>/dev/null && printf x) || return 1; \
root=$(builtin cd -P -- %(workspace)s >/dev/null 2>&1 && builtin pwd -P && printf x) || return 1; \
[ "$here" = "$root" ]; }
_qorqbot_prelaunch() { if [ -f %(marker)s ]; then %(trust)s >/dev/null 2>&1 || true; fi; }
_qorqbot_run_claude() { local m=${QORQBOT_MANAGED_CLAUDE:-}; \
if [ -n "$m" ] && [ "${m#/}" != "$m" ] && [ -f "$m" ] && [ -x "$m" ]; then \
DISABLE_AUTOUPDATER=1 DISABLE_UPDATES=1 "$m" "$@"; else command claude "$@"; fi; }
claude() { if ! _qorqbot_in_agent_root; then _qorqbot_run_claude "$@"; return $?; fi; _qorqbot_prelaunch; \
_qorqbot_run_claude --settings %(settings)s "$@"; }
"""


def _wrappers(launch_settings, consent_marker, workspace, trust_command):
    return _WRAPPERS % {"settings": launch_settings, "marker": consent_marker, "workspace": workspace,
                        "trust": trust_command}


def agent_shell(launch_settings: str, consent_marker: str, workspace: str, trust_command: str = ":") -> str:
    """The rcfile of the bash agent shell."""
    return ('# Generated Qorqut agent shell; keep personal shell setup.\n'
            'if [ -f "$HOME/.bashrc" ]; then . "$HOME/.bashrc"; fi\n'
            + _wrappers(launch_settings, consent_marker, workspace, trust_command))


# zsh has no --rcfile: an agent terminal starts with ZDOTDIR at .qorqut/zsh, and these restore the owner's own files.
ZSH_ENV = """# Generated Qorqut agent shell for zsh; loads your own .zshenv.
_qorqbot_zdotdir="$ZDOTDIR"
ZDOTDIR="${QORQBOT_USER_ZDOTDIR:-$HOME}"
if [ -f "$ZDOTDIR/.zshenv" ]; then . "$ZDOTDIR/.zshenv"; fi
QORQBOT_USER_ZDOTDIR="$ZDOTDIR"
ZDOTDIR="$_qorqbot_zdotdir"
unset _qorqbot_zdotdir
"""


def agent_zshrc(launch_settings: str, consent_marker: str, workspace: str, trust_command: str = ":") -> str:
    return ('# Generated Qorqut agent shell for zsh; loads your own .zshrc.\n'
            'ZDOTDIR="${QORQBOT_USER_ZDOTDIR:-$HOME}"\n'
            'if [ -f "$ZDOTDIR/.zshrc" ]; then . "$ZDOTDIR/.zshrc"; fi\n'
            'if [ "$ZDOTDIR" = "$HOME" ]; then unset ZDOTDIR; fi\n'
            'unset QORQBOT_USER_ZDOTDIR\n'
            + _wrappers(launch_settings, consent_marker, workspace, trust_command))


def start_parts(data: dict, instructions, skill_files: dict, *, always_skills: bool, inbox_available: bool,
                work_loop: str = "") -> dict:
    """What AGENTS.md carries beyond the workspace text. No live briefing: the file must stay byte-identical between
    preparations."""
    from qorqut_agentic.behavior.instructions import render_skills_from_files
    mandatory = data.get("mandatory_context") or {}
    rules, facts = (mandatory[key] if isinstance(mandatory.get(key), str) else "" for key in ("instructions", "context"))
    skills = render_skills_from_files(instructions, skill_files) if always_skills else ""
    note = data.get("inbox_session_note") if inbox_available else ""
    try:
        pointer = instructions.render("startup-briefing-pointer").strip()
    except KeyError:  # an older runtime-instructions snapshot has no such message
        pointer = ""
    context = "\n\n".join(filter(None, (note if isinstance(note, str) else "", facts, pointer)))
    return {"rules": rules, "skills": skills, "work_loop": work_loop, "context": context}


def _connections(resolver, data, workspace, previous):
    """Resolve the agent's connections and the helper files and server entries of the prepared ones."""
    native = getattr(resolver, "native_connections", None) or {}
    agent_id = data["agent_id"]
    status, extensions, names = {}, {}, []
    for name in external_connections(resolver, data):
        if name in native:
            connection = native[name]
            extensions[connection.server] = connection
            status[connection.server] = connection.status(resolver.paths, agent_id)
            name = connection.server
        names.append(name)
    prepared = [name for name in names if status.get(name, {"prepared": True})["prepared"]]
    # Previously prepared names stay managed, so a removed connection is cleared.
    previous = set(previous)
    managed = {"qorqut", "bazarlyk", *prepared, *previous}
    for connection in extensions.values():
        managed.update(connection.retires)
    preserved = _preserved_connections(workspace, managed)
    for server, connection in extensions.items():
        if connection.require_new_binding and server in prepared and server not in previous and server in preserved[2]:
            raise DomainError("projection_conflict", "An existing unmanaged connection requires reconciliation",
                              details={"servers": [server]})
    claude, codex, files = {}, {}, {}
    for server, connection in extensions.items():
        if server not in prepared:
            continue
        claude[server] = dict(connection.entry(resolver.paths, workspace, agent_id))
        codex[server] = dict(claude[server])
        if connection.tools:
            codex[server]["enabled_tools"] = list(connection.tools)
        codex[server].pop("type", None)
        claude[server].pop("required", None)
        for name, body in dict(connection.files(resolver.paths, workspace, agent_id)).items():
            files[_contribution_path(name, files)] = bytes(body)
    return names, prepared, status, extensions, preserved, claude, codex, files


def _claude_local(workspace, runtime, protected, read_roots, code_roots, prepared, extensions):
    """.claude/settings.local.json without its hooks."""
    def rule(tool, path, suffix="/**"):
        return f"{tool}({_absolute_rule(path)}{suffix})"
    allow = [rule("Edit", workspace / "work"), *(rule("Read", path) for path in read_roots),
             *(rule("Edit", path) for path in code_roots), "Read", "Glob", "Grep", "WebFetch", "WebSearch"]
    for server in prepared:
        connection = extensions.get(server)
        tools = connection.tools if connection and connection.tools else ("*",)
        allow += ["mcp__" + server + "__" + tool for tool in tools]
    allow += ["Bash", "Edit", "Write", "Agent"]
    deny = [rule("Edit", path, "" if path.name.endswith((".md", ".yaml", ".json")) else "/**") for path in protected]
    deny += [rule("Read", runtime), rule("Read", workspace / ".qorqut", "/credential"),
             *connector_gate_guard(workspace)]
    # dontAsk: no runtime popups; the service stays authoritative. MCP_TIMEOUT bounds the initial stdio startup.
    permissions = {"allow": allow, "deny": deny, "defaultMode": "dontAsk"}
    if code_roots:
        permissions["additionalDirectories"] = [str(path) for path in code_roots]
    return {"permissions": permissions, "env": {"MCP_TIMEOUT": "240000"}}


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
    """The context with a one-liner only for the ``described`` projects, and the complete project directory to write beside
    the start files; the context unchanged and None when none is described or the directory in it is not certain."""
    if not described:
        return context, None
    try:
        note = instructions.render("workspace-project-index").strip()
    except KeyError:  # an older runtime-instructions snapshot keeps the whole directory
        return context, None
    complete = project_directory(projects, agentic_view=view)
    if complete not in context:
        return context, None
    short = project_directory(projects, agentic_view=view, described=set(described))
    return context.replace(complete, f"{short}\n{note}", 1), complete


def build_projection(resolver, config, *, registration_id: str, endpoint: str, interpreter: str,
                     capture_transcripts: bool = True, checkpoint_protocol: dict | None = None,
                     interpreter_validator: Callable[[str], bool] | None = None,
                     codex_permission_mode: str | None = None, previous_connections=(),
                     described_projects=None) -> Projection:
    if type(capture_transcripts) is not bool:
        raise DomainError("invalid_configuration", "Transcript capture selection must be a boolean")
    data = config.to_dict()
    mode = "bypass" if codex_permission_mode is None else codex_permission_mode or "scoped"
    workspace = Path(data["workspace"])
    terminal = _terminal_mode(resolver)
    registration = str(workspace / ".qorqut/registration.json")
    executable = str(Path(interpreter).absolute())
    from qorqut.installation import helper_launcher
    stable_helper = helper_launcher()

    def helper(module, *extra):
        start = [stable_helper, module] if stable_helper else [executable, "-I", "-m", module]
        return [*start, "--registration", registration, *extra]

    if interpreter_validator is not None and not callable(interpreter_validator):
        raise DomainError("invalid_configuration", "Interpreter validation callback is invalid")
    available = interpreter_validator(executable) if interpreter_validator is not None else Path(executable).is_file()
    if not isinstance(available, bool) or not available:
        raise DomainError("preparation_error", "The installed Python interpreter is unavailable")
    command = _programs.hook_command("claude-code", helper("qorqut.bootstrap.claude_session"))
    header_command = _programs.command(helper("qorqut.bootstrap.mcp_headers"))
    mcp_program = helper("qorqut.bootstrap.mcp_reconnect")
    mcp_command = _programs.client_command(mcp_program[0], mcp_program[1:], launcher=workspace / ".qorqut/mcp-bridge")
    mcp_launcher = _programs.launcher_text(mcp_program)
    endpoint = service_url(endpoint)
    connections, prepared, connection_status, extensions, preserved, claude_servers, codex_servers, extension_files = (
        _connections(resolver, data, workspace, previous_connections))
    preserved_servers, preserved_enabled, _, preserved_codex = preserved
    defaults = {"enableAllProjectMcpServers": False,
                "enabledMcpjsonServers": ["qorqut", *prepared, *preserved_enabled],
                "permissions": tool_permissions(data["tools"])}
    runtime_root = resolver.paths.runtime
    protected = [workspace / name for name in ("agent.yaml", "CLAUDE.md", "AGENTS.md", ".codex", ".agents",
                                               ".mcp.json", ".claude", ".qorqut", "PLAN.md", "notes")]
    protected += [runtime_root, resolver.paths.context, resolver.paths.operations / "CLAUDE.md"]
    read_roots, code_roots, work_roots = [], [], []  # work_roots: the projects' work/, which Codex may write
    role = data["role"]["id"]
    ordubashy, session = role == "ordubashy", role == "session"
    with resolver.database.read() as uow:
        from qorqut.management.identity import configured_ordubashy
        always_skills = ordubashy and configured_ordubashy(uow) == data["agent_id"]
        projects = uow.connection.execute("SELECT * FROM projects WHERE archived_at IS NULL ORDER BY id").fetchall()
        for project in projects:
            if (code_root := _project_code_root(resolver, project)) is not None:
                code_roots.append(code_root)
            folder = project_root(resolver.paths, project)
            work_roots.append(folder / "work")
            protected += [folder / part for part in ("CLAUDE.md", "context", "tasks", "log")]
            read_roots += [folder / part for part in ("context", "analytics", "assets")]
        if session and described_projects is None:
            described_projects = _task_projects(uow.connection, data["agent_id"])
    if session and described_projects:
        protected.append(workspace / PROJECT_INDEX)
    local = _claude_local(workspace, runtime_root, protected, read_roots, code_roots, prepared, extensions)
    hooks = local["hooks"] = {
        "SessionStart": [{"matcher": "startup|resume|clear|compact|fork", **command_hook(command, 240)}],
        "UserPromptSubmit": [command_hook(command, 240)]}
    if capture_transcripts:
        snapshot = _programs.hook_command("claude-code", helper("qorqut.bootstrap.transcript_snapshot"))
        for event in ("Stop", "SessionEnd"):
            hooks[event] = [command_hook(snapshot, 3)]
    # Codex trusts the exact hook definition, so release-specific paths stay inside the prepared launcher.
    codex_launch = _programs.launcher_command(workspace / ".qorqut/codex-hook")

    def codex_hook(target):
        return _programs.hook_command("codex", [*codex_launch, target])

    codex_config, codex_hooks = configuration(
        workspace=workspace, endpoint=endpoint, header_command=header_command, command=codex_hook("bootstrap"),
        snapshot_command=codex_hook("lifecycle"), mcp_command=mcp_command, protected=protected,
        read_denied=[runtime_root, workspace / ".qorqut/credential"], write_roots=[*code_roots, *work_roots],
        delegate_operations=ordubashy, external_servers=codex_servers, preserved_servers=preserved_codex,
        permission_mode=mode, model_default=role_model_default(role))
    activity_script = str(workspace / ".qorqut/activity-hook.py")  # standalone: no application import per action

    def activity_target(runtime):
        if stable_helper:
            return helper("qorqut.bootstrap.activity_hook", "--runtime", runtime)
        return [executable, "-I", activity_script, "--registration", registration, "--runtime", runtime]

    activity = _programs.hook_command("claude-code", activity_target("claude-code"))
    add_activity_hooks(hooks, activity, "claude-code")
    # The connector gate outlasts its own request timeout because a timed-out hook lets the call continue; the
    # skill-read gate is meant to fail open.
    hooks["PreToolUse"].append({'matcher': 'mcp__claude_ai_.*', 'hooks': [  # test_connector_gate reads this text
        {'type': 'command', 'command': activity + ' --connector-gate', 'timeout': 30}]})
    skill_gate = command_hook(activity + " --skill-gate", 5)
    hooks["PreToolUse"].append({"matcher": "mcp__qorqut__.*", **skill_gate})
    hooks["PostToolUse"].append({"matcher": "Skill", **skill_gate})
    add_activity_hooks(codex_hooks, codex_hook("activity"), "codex")
    profile = {key: data[key] for key in (
        "schema_version", "agent_id", "profile_revision", "name", "display_name", "status", "runtime", "role", "scope",
        "assignment_brief", "plugins", "tool_policy", "presentation", "created_at")}
    profile["generated"] = True
    from qorqut.agentic.text import render
    from qorqut_agentic.behavior.workspace import documents
    view = resolver.require_agentic_view()
    boundary = render(view, "host", "app/qorqut/agentic/assets/software-ownership.md")
    if not boundary.strip():
        raise DomainError("agentic_resource_unavailable", "Managed software ownership guidance is empty")
    inbox_available = not session and any(
        tool["canonical_operation"] == "inbox_list" and tool["available"] for tool in data["tools"])
    originals = {}
    skill_files, selected = skill_projection(resolver, data, originals=originals)
    from qorqut_agentic.behavior.instructions import ALWAYS_SKILLS, SKILL_ROOTS
    start_files = dict(skill_files)
    for name in ALWAYS_SKILLS:
        if name in originals and "SKILL.md" in originals[name]:
            for root in SKILL_ROOTS.values():
                start_files[f"{root}/{name}/SKILL.md"] = originals[name]["SKILL.md"]
    instructions = view.runtime_instructions()
    parts = start_parts(data, instructions, start_files, always_skills=always_skills, inbox_available=inbox_available,
                        work_loop=role_workflow.work_loop(view, ordubashy=ordubashy, session=session))
    project_index = None
    if session:
        parts["context"], project_index = _shorten_directory(
            view, instructions, parts["context"], [dict(project) for project in projects], described_projects)
    instruction_documents = documents(
        instructions, display_name=data["display_name"], agent_id=data["agent_id"], software_boundary=boundary,
        extension_orientations=[connection.orientation(server in prepared, ordubashy, agentic_view=view)
                                for server, connection in extensions.items()],
        ordubashy=ordubashy, code_roots=code_roots, delegate_operations=ordubashy, inbox_available=inbox_available,
        session=session,
        # Claude Code shows a session these folders itself, from additionalDirectories.
        paths_listed=session and data["runtime"] == "claude-code",
        guidance="".join(connection.guidance(agentic_view=view)
                         for server, connection in extensions.items() if server in prepared), **parts)
    codex_launcher = _programs.mode_launcher(
        {"bootstrap": helper("qorqut.bootstrap.claude_session", "--runtime", "codex"),
         "lifecycle": helper("qorqut.bootstrap.codex_session"), "activity": activity_target("codex")},
        header="# Generated by trusted agent preparation. No model or watcher starts during preparation.\n")
    kinds = {entry.name: entry.effect_kind for entry in resolver.registry.entries()}
    read_operations = sorted({name for tool in data["tools"]
                              if tool["available"] and kinds.get(tool["canonical_operation"]) == "read"
                              for name in (tool["canonical_operation"], *tool["exposed_aliases"])})
    files = {
        runtime_instructions.HELPER: Path(runtime_instructions.__file__).read_bytes(),
        ".qorqut/mcp-bridge": mcp_launcher.encode(),
        ".qorqut/codex-hook": codex_launcher.encode(),
        ".qorqut/activity-hook.py": Path(__file__).with_name("activity_hook.py").read_bytes(),
        ".qorqut/agentic": _programs.launcher_text(helper("qorqut.agentic.client")).encode(),
        "agent.yaml": yaml.safe_dump(profile, sort_keys=False, allow_unicode=False).encode(),
        "CLAUDE.md": instruction_documents["CLAUDE.md"],
        "AGENTS.md": instruction_documents["AGENTS.md"],
        ".codex/config.toml": codex_config,
        ".codex/hooks.json": _json_bytes({"hooks": codex_hooks}),
        ".mcp.json": _json_bytes({"mcpServers": {
            **preserved_servers,
            "qorqut": {"type": "stdio", "command": mcp_command[0], "args": mcp_command[1:], "timeout": 240000},
            **claude_servers}}),
        ".claude/settings.json": _json_bytes(defaults),
        ".claude/settings.local.json": _json_bytes(local),
        ".qorqut/registration.json": _json_bytes({
            "operational_intake_enabled": always_skills, "schema_version": 1, "registration_id": registration_id,
            "agent_id": data["agent_id"], "workspace": str(workspace), "service_url": endpoint,
            "credential_file": ".qorqut/credential", "capture_transcripts": capture_transcripts,
            "checkpoint_protocol": dict(checkpoint_protocol or {}), "read_operations": read_operations,
            **extension_registration(resolver, data["agent_id"]),
            **({"runtime_mode": "terminal"} if terminal else {})}),
    }
    # Passed with --settings at each launch, which outranks the owner's own Claude settings without changing them.
    from qorqut.managed_runtime.clients import (CLAUDE_CONNECTORS_SETTING, CLAUDE_MEMORY_SETTING,
                                                CODEX_PROJECT_DOC_MAX_BYTES, claude_compaction_setting)
    denied = [*DENIED_CLAUDE_TOOLS, *(ORDUBASHY_DENIED_CLAUDE_TOOLS if ordubashy else ())]
    files[".qorqut/claude-launch-settings.json"] = _json_bytes({
        "permissions": {"defaultMode": "bypassPermissions", "deny": denied}, **CLAUDE_MEMORY_SETTING,
        **CLAUDE_CONNECTORS_SETTING, **claude_compaction_setting(ordubashy=ordubashy)})
    if terminal:  # only then, so that a managed projection and its hashes are unchanged
        from qorqut.agent_trust import marker_path
        trust = _programs.command((executable, "-I", "-m", "qorqut.agent_trust", "ensure", "--runtime",
                                   str(runtime_root), "--folder", str(workspace)))
        values = (_programs.quote(str(workspace / ".qorqut/claude-launch-settings.json")),
                  _programs.quote(str(marker_path(runtime_root))), _programs.quote(str(workspace)), trust)
        for name, text in zip(SHELL_FILES, (agent_shell(*values), ZSH_ENV, agent_zshrc(*values))):
            files[name] = text.encode()
    if any(name in files for name in extension_files):
        raise DomainError("invalid_configuration", "An extension helper duplicates a generated file")
    files.update(extension_files)
    files.update(skill_files)
    if project_index:
        files[PROJECT_INDEX] = (project_index + "\n").encode()
    # Codex silently cuts a longer AGENTS.md.
    if (size := len(files["AGENTS.md"])) > CODEX_PROJECT_DOC_MAX_BYTES:
        raise DomainError("preparation_error",
                          f"AGENTS.md would be {size:,} bytes, more than the {CODEX_PROJECT_DOC_MAX_BYTES:,} bytes "
                          "Codex reads from it. Shorten the rules, context or skills this agent is given.",
                          details={"bytes": size, "limit": CODEX_PROJECT_DOC_MAX_BYTES})
    from .browser import SKILL_NAME
    if role == ORDUBASHY_ROLE and SKILL_NAME in selected:
        if stable_helper:
            browser = [stable_helper, "qorqut.bootstrap.browser_entry", "--workspace", str(workspace)]
        else:
            browser = [executable, "-I", "-c", "from qorqut.bootstrap.browser import main; raise SystemExit(main("
                       + repr(str(workspace)) + "))"]
        files[".qorqut/browser"] = _programs.launcher_text(browser, forward_arguments=True).encode()

    def digest(wanted):
        return files_digest({name: body for name, body in files.items() if wanted(name)})

    metadata = {
        "schema_version": 1,
        "helper_runtime": {"executable": stable_helper or executable, "stable": bool(stable_helper)},
        "codex_permission_mode": mode,
        "native_guidance_digest": data["native_guidance_digest"],
        "project_code_roots": [str(path) for path in code_roots],
        "files": {name: content_hash(body) for name, body in sorted(files.items())},
        "selected_skills": selected,
        "external_connections": connections,
        "prepared_connections": prepared,
        "connection_status": connection_status,
        "artifact_refs": {"role": data["role"],
                          "plugins": [{key: item[key] for key in ("id", "version", "digest")}
                                      for item in data["plugins"]]},
        "settings_digest": digest({".mcp.json", ".claude/settings.json", ".claude/settings.local.json"}.__contains__),
        "skills_digest": digest(lambda name: name.startswith(".claude/skills/")),
        "tool_configuration_version": TOOL_CONFIGURATION_VERSION,
        "tool_configuration": tool_fingerprint(data["tools"]),
    }
    if session:  # the next preparation keeps this choice
        metadata["described_projects"] = sorted(described_projects) if project_index else []
    if resolver.native_guidance_digest(data) != data["native_guidance_digest"]:
        raise DomainError("agentic_revision_conflict", "Managed native guidance changed during projection",
                          retryable=True)
    resolver.check_agentic_revision(data["agentic_catalog_revision"])
    return Projection(files, metadata)


def inspect_projection(workspace: Path, projection: dict, *, runtime="claude-code") -> list[str]:
    """Sorted names that drifted from the recorded projection for one client."""
    drift = set()
    expected = projection.get("files", {})
    for name, digest in expected.items():
        if file_runtime(name) not in (None, runtime):
            continue
        path = workspace / relative_path(name)
        if (path_has_symlink(path) or not path.is_file() or content_hash(safe_io.read_bytes(path)) != digest
                or name == ".qorqut/agentic" and not _private_files.mode_of(path.stat()) & 0o100):
            drift.add(name)
    directory = ".agents/skills" if runtime == "codex" else ".claude/skills"
    skills = workspace / directory
    if path_has_symlink(skills):
        drift.add(directory)
    elif skills.exists():
        for path in managed_skill_directories(workspace, runtime=runtime):
            if path.is_symlink() or not path.is_dir():
                drift.add(str(path.relative_to(workspace)))
                continue
            found = {child.relative_to(workspace).as_posix() for child in path.rglob("*")
                     if child.is_file() or child.is_symlink()}
            drift.update(found - set(expected))
            if path.name not in projection.get("selected_skills", {}) and not core_generated_skill(path.name):
                drift.add(path.relative_to(workspace).as_posix())
    return sorted(drift)


def connector_gate_guard(workspace: Path) -> list[str]:
    """Deny rules that keep an agent from editing away its own approval hook."""
    files = (".claude/settings.json", ".claude/settings.local.json", ".qorqut/activity-hook.py")
    return [*(f"Edit({_absolute_rule(workspace / name)})" for name in files),
            "Bash(*.claude/settings*)", "Bash(*.qorqut/activity-hook*)"]


def _write_file(path: Path, data: bytes, *, private=False, executable=False) -> bool:
    """False when the file already held these bytes with this mode."""
    if path_has_symlink(path):
        raise DomainError("projection_conflict", "Generated projection cannot follow symlinks")
    return safe_io.atomic_write(path, data, mode=0o700 if executable else 0o600 if private else 0o644,
                                enforce_mode=private or executable)


class _WorkspaceTransaction:
    """Records workspace changes so that a failed preparation restores the previous state."""

    def __init__(self, workspace: Path) -> None:
        self.workspace = workspace
        self.changed = []  # (path, previous bytes, previous mode, written hash or None for a removal)
        self.created = {}  # missing directories, used as an ordered set

    def _note_missing(self, current: Path) -> None:
        missing = []
        while not (current.exists() or current.is_symlink()):
            missing.append(current)
            if current == self.workspace or current.parent == current:
                break
            current = current.parent
        self.created.update(dict.fromkeys(reversed(missing)))

    def mkdir(self, path: Path) -> None:
        self._note_missing(path)
        safe_io.mkdir(path)

    @staticmethod
    def _snapshot(path: Path):
        if not path.exists():
            return None, None
        return safe_io.read_bytes(path), _private_files.mode_of(path.stat(), mask=0o7777)

    def write(self, path: Path, data: bytes, **options) -> None:
        if path_has_symlink(path):
            raise DomainError("projection_conflict", "Generated projection cannot follow symlinks")
        entry = (path, *self._snapshot(path), hashlib.sha256(data).hexdigest())
        self._note_missing(path.parent)
        self.changed.append(entry)  # first, so a failure after the rename still rolls back
        if not _write_file(path, data, **options):
            self.changed.pop()

    def unlink(self, path: Path) -> None:
        if path_has_symlink(path) or not path.exists():
            return
        entry = (path, *self._snapshot(path), None)
        safe_io.unlink(path, missing_ok=True)
        self.changed.append(entry)

    def rollback(self) -> None:
        for path, original, mode, written in reversed(self.changed):
            if written is None:
                if not path.exists():
                    safe_io.atomic_write(path, original, mode=mode, expected_hash=None, enforce_mode=True)
            elif safe_io.file_hash(path) == written:
                if original is None:
                    safe_io.unlink(path, expected_hash=written, missing_ok=True)
                else:
                    safe_io.atomic_write(path, original, mode=mode, expected_hash=written, enforce_mode=True)
        for folder in reversed(self.created):
            if folder.is_dir() and not path_has_symlink(folder) and not any(folder.iterdir()):
                safe_io.remove_empty_tree(folder)


def prepare_agent(resolver, principal: Principal, *, endpoint: str, versions: dict | None = None,
                  interpreter: str | None = None, migrate_legacy: bool = False, capture_transcripts: bool = True,
                  interpreter_validator: Callable[[str], bool] | None = None,
                  codex_permission_mode: str | None = None) -> dict:
    """Trusted backend preparation of an already approved profile."""
    from qorqut_operations.storage.admission import InstallationRecoveryLock
    with preparation_lock(resolver.paths, principal.id), InstallationRecoveryLock(resolver.locks.recovery).writer():
        return _prepare_agent_locked(
            resolver, principal, endpoint=endpoint, versions=versions, interpreter=interpreter,
            migrate_legacy=migrate_legacy, capture_transcripts=capture_transcripts,
            interpreter_validator=interpreter_validator, codex_permission_mode=codex_permission_mode)


def _refuse_unmanaged(workspace, registration, old, migrate_legacy):
    unmanaged = [path.name for path in managed_skill_directories(workspace)
                 if path.name not in old.get("selected_skills", {}) and not core_generated_skill(path.name)]
    if unmanaged:
        raise DomainError("projection_conflict",
                          "Unknown manually added skills at Qorqut-managed names require reconciliation",
                          details={"skills": unmanaged})
    if not registration and not migrate_legacy and any(
            (workspace / name).exists() for name in (
                ".claude/settings.json", ".claude/settings.local.json", ".mcp.json", ".codex/config.toml",
                ".codex/hooks.json", "AGENTS.md")):
        raise DomainError("projection_conflict", "Existing project configuration needs an explicit migration preview")


def _usable_token(resolver, principal, workspace, credential_id):
    """The folder's token when it still matches a live credential of this agent, else None."""
    with resolver.database.read() as uow:
        credential = uow.repository("credentials").get(credential_id)
    if credential and credential["principal_id"] != principal.id:
        raise DomainError("registration_conflict", "Prepared credential belongs to a different principal")
    try:
        token = auth_headers({"workspace": str(workspace), "credential_file": ".qorqut/credential"})["Authorization"][7:]
    except DomainError:
        return None
    if (not credential or credential["revoked_at"]
            or credential["expires_at"] and credential["expires_at"] <= utc_now()
            or hashlib.sha256(token.encode()).hexdigest() != credential["token_hash"]):
        return None
    return token


def _stage_workspace(staged, workspace, old, projection, token):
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
        staged.write(workspace / name, body, executable=name == ".qorqut/agentic",
                     private=name.startswith(".qorqut/") or name == ".claude/settings.local.json")
    for name in RETIRED_START_FILES:
        if not path_has_symlink(workspace / name):
            staged.unlink(workspace / name)
    for name in RETIRED_SKILL_FILES:  # only the copy an earlier preparation recorded
        path = workspace / name
        if name in old.get("files", {}) and not path_has_symlink(path):
            staged.unlink(path)
            folder = path.parent
            if folder.is_dir() and not path_has_symlink(folder) and not any(folder.iterdir()):
                safe_io.remove_empty_tree(folder)
    staged.write(workspace / ".qorqut/credential", (token + "\n").encode(), private=True)
    ignore = workspace / ".gitignore"
    try:
        previous = safe_io.read_bytes(ignore).decode()
    except FileNotFoundError:
        previous = ""
    wanted = (".qorqut/", ".mcp.json", ".claude/settings.local.json", ".claude/skills/", ".codex/", ".agents/skills/",
              "transcripts/")
    present = previous.splitlines()
    text = previous.rstrip() + "\n" + "\n".join(entry for entry in wanted if entry not in present) + "\n"
    staged.write(ignore, text.lstrip("\n").encode())


def _prepare_agent_locked(resolver, principal: Principal, *, endpoint: str, versions: dict | None = None,
                          interpreter: str | None = None, migrate_legacy: bool = False,
                          capture_transcripts: bool = True,
                          interpreter_validator: Callable[[str], bool] | None = None,
                          codex_permission_mode: str | None = None) -> dict:
    from qorqut_operations.application import Application
    interpreter = interpreter if interpreter is not None else sys.executable  # keep a venv symlink unresolved
    versions = installed_versions() if versions is None else versions
    reports = {runtime: runtime_compatibility(runtime, versions.get(runtime, "")) for runtime in RUNTIMES}
    compatibility = {"supported": any(report["supported"] for report in reports.values()), "runtimes": reports}
    if not compatibility["supported"]:
        raise DomainError("unsupported_runtime", "No installed agent CLI meets the supported preparation baseline",
                          details=compatibility)
    config = resolver.resolve_agent_config(principal)
    data = config.to_dict()
    if data["role"]["id"] not in SUPPORTED_GLOBAL_ROLES:
        raise DomainError("unsupported_role", "Only the supported global roles operate; this profile may be read or "
                          "deactivated but not prepared")
    workspace = Path(data["workspace"])
    if any(path_has_symlink(workspace / name) for name in
           (".claude", ".claude/skills", ".codex", ".agents", ".agents/skills", ".qorqut", "notes", "work")):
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
    _refuse_unmanaged(workspace, registration, old, migrate_legacy)
    registration_id = registration["id"] if registration else new_id()
    instance_guidance = seed_instance_guidance(resolver, data)
    projection = build_projection(
        resolver, config, registration_id=registration_id, endpoint=endpoint, interpreter=interpreter,
        capture_transcripts=capture_transcripts, checkpoint_protocol=checkpoint_protocols(reports),
        interpreter_validator=interpreter_validator, codex_permission_mode=codex_permission_mode,
        previous_connections=old.get("prepared_connections", old.get("external_connections", [])),
        # Chosen at a session's first preparation and kept: a changed start file is sent again in full.
        described_projects=old.get("described_projects", []) if registration else None)
    if registration and not migrate_legacy:
        if any(file_runtime(name) == "codex" and name not in old.get("files", {}) and (workspace / name).exists()
               for name in projection.files):
            raise DomainError("projection_conflict",
                              "Existing Codex files need explicit migration before Qorqut can manage them")
    previous_id = credential_id = registration["credential_id"] if registration else None
    token = _usable_token(resolver, principal, workspace, previous_id) if previous_id else None
    rotate = token is None
    if rotate:
        token, credential_id = secrets.token_urlsafe(48), new_id()
    staged = _WorkspaceTransaction(workspace)
    try:
        _stage_workspace(staged, workspace, old, projection, token)
        # Credential and registration commit after the files are staged: a refusal here leaves neither behind.
        with resolver.database.transaction() as uow:
            Application.ensure_writes_open(uow)
            resolver.check_agentic_revision(data["agentic_catalog_revision"])
            current, _ = resolver.profile(principal, connection=uow.connection)
            if current.revision != data["profile_revision"]:
                raise DomainError("revision_conflict",
                                  "Profile changed during preparation; prepare the current revision")
            if rotate:
                credentials = uow.repository("credentials")
                credentials.insert({"id": credential_id, "principal_id": principal.id,
                                    "token_hash": hashlib.sha256(token.encode()).hexdigest(),
                                    "metadata_json": {"registration_id": registration_id}})
                replaced = credentials.get(previous_id) if previous_id else None
                if replaced and not replaced["revoked_at"]:
                    credentials.update(previous_id, {"revoked_at": utc_now()}, expected_revision=replaced["revision"])
            values = {"principal_id": principal.id, "workspace": str(workspace), "service_url": service_url(endpoint),
                      "credential_id": credential_id, "profile_revision": current.revision,
                      "settings_digest": projection.metadata["settings_digest"],
                      "skills_digest": projection.metadata["skills_digest"],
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
    return {"agent_id": principal.id, "profile_revision": data["profile_revision"],
            "effective_config_id": result.effective_config_id, "workspace": str(workspace),
            "connection_status": projection.metadata["connection_status"], "instance_guidance": instance_guidance,
            **result.to_dict()["preparation"]}


def prepare_claude_agent(resolver, principal, *, claude_version, **kwargs):
    """Entry point kept for older callers and pinned installations."""
    if not compatibility_report(claude_version)["supported"]:
        raise DomainError("unsupported_claude", "Installed Claude Code lacks the supported preparation baseline")
    return prepare_agent(resolver, principal, versions={"claude-code": claude_version}, **kwargs)
