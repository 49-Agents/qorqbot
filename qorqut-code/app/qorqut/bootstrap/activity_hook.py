"""Standalone observation hook. Record locally; never invoke a model.

The installed helper runs this module without importing project preparation.
Linux uses the standard library; macOS uses the installed process helper and psutil.
Windows reads a file's privacy, its boot identity and its locks through the installed system layer, because a plain
stat there says nothing about who may read the file and it keeps no /proc. Every system starts the detached notes
reporter through that layer, which is loaded only when there is a report.
The shared service samples these small files once per minute.
"""
# Also run as a bare script (notes_flare, standalone installs): top-level imports are stdlib only.
import argparse
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import sys
import time
import uuid
# What only some tool calls use is imported where it is used: every tool call starts this program again.

try:
    import fcntl
except ImportError:
    fcntl = None

PROC_ROOT = Path("/proc")
FOLDER_FLAGS = getattr(os, "O_DIRECTORY", 0)  # 0 on Windows
CONNECTOR_TIMEOUT = 20
HOOK_BYTES = 4 * 1024 * 1024
REGISTRATION_BYTES = 1024 * 1024  # also bounds the used list, which only holds names the registration watches
PHASES = {"SessionStart": "idle", "UserPromptSubmit": "running", "PreToolUse": "running", "PostToolUse": "running",
          "PostToolUseFailure": "running", "PermissionRequest": "idle", "Stop": "idle", "Interrupt": "idle",
          "SessionEnd": "offline"}
FINISHED = ("PostToolUse", "PostToolUseFailure")
ACTIONS = ("PreToolUse", *FINISHED)
# Record saves that answer a completion reminder never make the turn dirty again.
BOOKKEEPING = frozenset({"agent_work_update", "inbox_acknowledge", "inbox_resolve", "tasks_comment", "tasks_update",
    "notes_create", "notes_update", "operations_describe", "agents_message_recipients",
    "actions_record", "actions_correct", "actions_withdraw"})
HANDOFF = "compaction_handoff_file"
# Claude tools that neither edit nor run; subagent tools report their own hooks.
CLAUDE_READS = frozenset({"Read", "Glob", "Grep", "LS", "NotebookRead", "WebFetch", "WebSearch", "ToolSearch",
    "TodoWrite", "Skill", "Monitor", "Agent", "Task", "TaskOutput", "BashOutput", "KillShell", "TaskStop",
    "ListMcpResourcesTool", "ReadMcpResourceTool", "AskUserQuestion", "EnterPlanMode", "ExitPlanMode"})
# What is not the owner's own words; the rules are a copy of native_chat's, kept identical.
CLAUDE_PASTE = re.compile(r'\s*<pasted_content id="([0-9a-fA-F]+)">\n(.*?)\n</pasted_content id="\1">\s*', re.S)
INTERRUPT_RECORD = re.compile(r"\[Request interrupted by user(?: for tool use)?\]")
OPENING_TAG = re.compile(r"<[A-Za-z].*>", re.S)
MESSAGE_MARKER = re.compile(r'<qorqut-system-input\s+id="message-[A-Za-z0-9_-]+"')
LEADING_SPACE = " \t\n\r\x0b\x0c"
MANAGED_MENU_COMMANDS = frozenset({"/model", "/resume", "/cost", "/usage", "/status", "/context", "/permissions", "/mcp",
                                   "/memory", "/agents", "/config", "/doctor", "/help", "/clear"})
_EXPECTED_CHECKPOINT = {"validation_error", "forbidden", "permission_denied", "inactive_agent", "invalid_credential",
                        "missing_credential", "maintenance", "busy", "inbox_session_superseded"}
class CheckpointError(ValueError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def checkpoint_error(payload):
    error = payload.get("error", {}) if isinstance(payload, dict) else {}
    code = error.get("code") if isinstance(error, dict) else None
    code = "invalid_credential" if code == "unauthenticated" else code  # a revoked registration
    return CheckpointError(code if code in _EXPECTED_CHECKPOINT else "checkpoint_unavailable")


def _line(value):
    return json.dumps(value, separators=(",", ":")) + "\n"


def _sha256(text):
    import hashlib  # on demand: this program starts for every tool call
    return hashlib.sha256(text.encode()).hexdigest()


def _listed(mapping, key):
    value = mapping.get(key)
    return value if isinstance(value, list) else []


def _first_text(mapping, *keys):
    return next((value for key in keys if isinstance(value := mapping.get(key), str) and value), None)


def _uuid_text(value):
    try:
        return str(uuid.UUID(value))
    except (ValueError, TypeError, AttributeError):
        return None


def _deny(reason):
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                   "permissionDecisionReason": reason}}


def with_context(output, event, text):
    specific = dict(output.get("hookSpecificOutput") or {})
    specific["hookEventName"] = event
    specific["additionalContext"] = "\n\n".join(filter(None, [specific.get("additionalContext"), text]))
    return {**output, "hookSpecificOutput": specific}


def safe_path(path):
    return not any(part.is_symlink() for part in (path, *path.parents))


def agentic_policy(registration_path):
    import importlib.util
    path = Path(registration_path).parent / "agentic-instructions.py"
    if not safe_path(path):
        raise ValueError("Agentic hook helper cannot be a symlink")
    spec = importlib.util.spec_from_file_location("prepared_agentic_instructions", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def operation_name(tool):
    """The last part of a tool name, whether its parts are joined by ``__`` or ``.``."""
    return tool.replace(".", "__").rsplit("__", 1)[-1]


def substantive(tool, arguments=None, reads=frozenset()):
    operation = operation_name(tool)
    if not operation or tool in CLAUDE_READS or operation in reads or operation.endswith(("_get", "_list", "_describe")):
        return False
    # A Project note is work; only the old private notes were bookkeeping.
    return operation not in BOOKKEEPING or (operation == "notes_create" and isinstance(arguments, dict)
                                            and "target_project_id" in arguments)


def stat_fields(proc, pid):
    """A process's ``stat`` after the command name: state at 0, parent at 1, start ticks at 19."""
    return (proc / str(pid) / "stat").read_text().rsplit(")", 1)[1].split()


def pid_identity(pid, proc, mac):
    """``pid:start`` of a live process, so that a reused PID never matches, else None."""
    try:
        if mac:
            from qorqut.process_info import pid_identity as native_identity
            return native_identity(pid)
        fields = stat_fields(proc, pid)
        return None if fields[0] == "Z" else f"{pid}:{fields[19]}"
    except (OSError, IndexError):
        return None


def holds_owner(owner, proc, identity, mac):
    """An owner is ``pid:start``, plus ``:fd:device:inode`` for a thread of a shared server; the latter lives only
    while that descriptor holds its write lock."""
    parts = owner.split(":")
    if (len(parts) not in (2, 5) or not all(part.isascii() and part.isdigit() for part in parts)
            or identity(int(parts[0])) != ":".join(parts[:2])):
        return False
    if len(parts) == 2:
        return True
    if mac:
        return False  # open files do not prove a held lock
    pid, _, descriptor, device, inode = parts
    try:
        current = (proc / pid / "fd" / descriptor).stat()
        if (current.st_dev, current.st_ino) != (int(device), int(inode)):
            return False
        for line in (proc / pid / "fdinfo" / descriptor).read_text().splitlines():
            fields = line.split()
            if fields[:1] == ["lock:"] and fields[2:6] == ["FLOCK", "ADVISORY", "WRITE", pid]:
                major, minor, locked = fields[6].split(":")
                return (int(major, 16), int(minor, 16), int(locked)) == (
                    os.major(current.st_dev), os.minor(current.st_dev), current.st_ino)
    except (OSError, ValueError, IndexError):
        pass
    return False


def lock_holder(descriptors, wanted, identity, alive):
    """The first live ``identity:fd:device:inode`` among the wanted entries of an ``fd`` folder."""
    for descriptor in descriptors.iterdir():
        try:
            if wanted(descriptor):
                info = descriptor.stat()
                owner = f"{identity}:{descriptor.name}:{info.st_dev}:{info.st_ino}"
                if alive(owner):
                    return owner
        except OSError:
            continue
    return None


def codex_home(home=None):
    return Path(home or os.environ.get("CODEX_HOME", str(Path.home() / ".codex"))).expanduser().resolve()


def process_identity(pid):
    return pid_identity(pid, PROC_ROOT, sys.platform == "darwin")


def owner_alive(owner):
    return holds_owner(owner, PROC_ROOT, process_identity, sys.platform == "darwin")


def session_owner(runtime, session_id):
    mac = sys.platform == "darwin"
    if mac:
        from qorqut import process_info
    pid = os.getppid()
    for _ in range(14):
        try:
            process = PROC_ROOT / str(pid)
            if mac:
                started = process_info.start_token(pid)
                executable, argv = process_info.exe(pid), process_info.cmdline(pid)
                if process_info.start_token(pid) != started:
                    raise ProcessLookupError(pid)
            else:
                executable = Path(str((process / "exe").readlink()).removesuffix(" (deleted)"))
                argv = [arg.decode(errors="replace") for arg in (process / "cmdline").read_bytes().split(b"\0") if arg]
            codex = runtime == "codex" and executable.name == "codex"
            # npm's Linux build is named claude.exe, also when an update deleted the running file.
            claude = runtime == "claude-code" and (
                executable.name in ("claude", "claude.exe") or "/claude/versions/" in str(executable)
                or any("/@anthropic-ai/claude-code/cli.js" in arg for arg in argv[:3]))
            if codex and "app-server" in argv:
                if mac:
                    return None
                lock = codex_home() / "thread-writer-locks" / (session_id + ".lock")
                return lock_holder(process / "fd", lambda fd: fd.readlink() == lock, process_identity(pid), owner_alive)
            if claude or codex and not {"exec", "queue"} & set(argv):
                identity = process_identity(pid)
                if mac and identity != f"{pid}:{started}":
                    raise ProcessLookupError(pid)
                return identity
            pid = process_info.parent_pid(pid) if mac else int(stat_fields(PROC_ROOT, pid)[1])
            if pid <= 1:
                break
        except (OSError, ValueError, IndexError):
            break
    return None


def write_state(path, value, *, durable=False):
    if not safe_path(path):
        raise ValueError("unsafe path")
    text = json.dumps(value, separators=(",", ":"))
    if fcntl is None:
        # The layer retries while another program holds the target open, which os.replace refuses on Windows.
        from qorqut_system import private_files
        from qorqut_system.errors import LayerError
        try:
            private_files.replace_entry(path.parent, path.name, text.encode(), sync=durable)
        except LayerError as problem:
            raise OSError(str(problem)) from None
        return
    import tempfile
    handle, temporary = tempfile.mkstemp(prefix=".activity-", dir=path.parent)
    try:
        with os.fdopen(handle, "w") as stream:
            stream.write(text)
            if durable:
                stream.flush()
                os.fsync(stream.fileno())
        os.replace(temporary, path)
        if durable and FOLDER_FLAGS:
            folder = os.open(path.parent, os.O_RDONLY | FOLDER_FLAGS)
            try:
                os.fsync(folder)
            finally:
                os.close(folder)
        elif durable:
            from qorqut_system import private_files
            private_files.fsync_directory(path.parent)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _continues(prompt, state):
    if not isinstance(prompt, str):
        return False
    if digest := state.get("continuation_sha256"):
        return _sha256(prompt) == digest
    return bool(state.get("continuation") and prompt == state["continuation"])


def owner_prompt(prompt, state, *, runtime="claude-code", ordubashy=False):
    """``state`` is the session's checkpoint state; ``ordubashy`` also counts the nudge carrying a message to a worker."""
    if not isinstance(prompt, str) or _continues(prompt, state or {}):
        return False
    if runtime == "claude-code" and (pasted := CLAUDE_PASTE.fullmatch(prompt)):
        prompt = pasted[2]
    opening = prompt.lstrip(LEADING_SPACE)
    if ordubashy and MESSAGE_MARKER.match(opening):
        return True
    if not prompt.strip() or INTERRUPT_RECORD.fullmatch(prompt.strip()) or OPENING_TAG.match(opening):
        return False
    words = prompt.split()
    command = words[0].lower()
    return command not in MANAGED_MENU_COMMANDS or command == "/model" and len(words) > 1


def turn_activity(hook, checkpoint, previous, runtime, watched, owner_turn, before):
    """``{root_turn_id, used[, owner_turn]}`` of this root turn for extension hooks, or None when unchanged."""
    event, root = hook.get("hook_event_name"), checkpoint.get("root_turn_id")
    if event not in ("UserPromptSubmit", "PreToolUse") or not root:
        return None
    same = previous.get("root_turn_id") == root
    used = list(_listed(previous, "used")) if same else []
    current = {"root_turn_id": root, "used": used}
    if owner_turn:
        # A turn no prompt started (a notification after a finished Stop) was started by no message.
        current["owner_turn"] = (
            previous["owner_turn"] if same and isinstance(previous.get("owner_turn"), bool) else
            event == "UserPromptSubmit"
            and owner_prompt(hook.get("prompt"), before or {}, runtime=runtime, ordubashy=True))
    tool = hook.get("tool_name")
    if event == "PreToolUse" and watched and isinstance(tool, str):
        turn = _uuid_text(hook.get("turn_id"))
        if runtime == "claude-code" or turn and turn == checkpoint.get("turn_id"):
            names = dict.fromkeys(skill_gate_operations(operation_name(tool), hook.get("tool_input")))
            used.extend([name for name in names if name in watched and name not in used])
    return None if current == previous else current


def checkpoint_activity(hook, previous, runtime, reads):
    current = dict(previous or {})
    event = hook.get("hook_event_name")
    start = event == "UserPromptSubmit"
    turn = hook.get("turn_id")
    if runtime == "claude-code":
        # Claude hooks carry no turn ID: mint one per prompt, or at the first action after a finished Stop.
        start = start or event in ACTIONS and current.get("ended") is True
        turn = str(uuid.uuid4()) if start else current.get("turn_id")
    turn = _uuid_text(turn)
    if turn is None:
        return current
    if start:
        if _continues(hook.get("prompt"), current):
            current["turn_id"] = turn
        elif current.get("turn_id") != turn:
            current = {"protocol": 1, "turn_id": turn, "root_turn_id": turn, "dirty_sequence": 0, "spent": False,
                       "state": "unobserved"}
    if current.get("turn_id") != turn:
        return current
    if event == "Stop" and runtime == "claude-code":
        current["ended"] = True
    if event not in ACTIONS:
        return current
    name, arguments = str(hook.get("tool_name", "")), hook.get("tool_input")
    action = substantive(name, arguments, reads)
    if operation_name(name) == "operations_batch":
        entries = arguments.get("operations") if isinstance(arguments, dict) else None
        if (isinstance(entries, list) and 0 < len(entries) <= 20
                and all(isinstance(e, dict) and isinstance(e.get("operation"), str) for e in entries)):
            action = any(substantive(e["operation"], e.get("arguments"), reads) for e in entries)
    tool_id = hook.get("tool_use_id")
    pending = list(current.get("pending_tool_ids", []))
    started = bool(tool_id and tool_id in pending)
    # Counted before it starts, so a review ending a batch sees it and the outer PostToolUse does not dirty it again.
    if action and not started:
        current["dirty_sequence"] = min(current["dirty_sequence"] + 1, 2**63 - 1)
    if tool_id and isinstance(tool_id, str) and len(tool_id) <= 200:
        current["pending_tool_ids"] = ((pending if started else pending + [tool_id])[-16:] if event == "PreToolUse"
                                       else [other for other in pending if other != tool_id])
    return current


def checkpoint_post(registration, body, *, route="/api/agent/checkpoint", timeout=10):
    from urllib.error import HTTPError
    from urllib.parse import urlsplit
    from urllib.request import HTTPRedirectHandler, Request, build_opener

    class NoRedirects(HTTPRedirectHandler):
        def redirect_request(self, *args, **kwargs):
            return None

    url = urlsplit(registration["service_url"])
    if (url.scheme not in ("http", "https") or not url.hostname or url.username or url.password or url.query
            or url.fragment or url.path.rstrip("/") not in ("", "/mcp")):
        raise ValueError("invalid endpoint")
    path = Path(registration["workspace"]) / ".qorqut/credential"
    if not safe_path(path):
        raise ValueError("invalid credential")
    size, exposed = private_size(path)
    if exposed or size > 1024:
        raise ValueError("invalid credential")
    token = path.read_text().strip()
    if not 32 <= len(token) <= 512 or any(char.isspace() for char in token):
        raise ValueError("invalid credential")
    if route not in ("/api/agent/checkpoint", "/api/agent/attention-hook", "/api/agent/connector-gate"):
        raise ValueError("invalid hook endpoint")
    request = Request(f"{url.scheme}://{url.netloc}{route}", data=json.dumps(body).encode(),
                      headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"}, method="POST")
    try:
        with build_opener(NoRedirects()).open(request, timeout=timeout) as response:
            raw = response.read(HOOK_BYTES + 1)
    except HTTPError as error:
        try:
            payload = json.loads(error.read(16385))
        except (OSError, ValueError, TypeError):
            payload = None
        raise checkpoint_error(payload) from None
    if len(raw) > HOOK_BYTES:
        raise ValueError("oversized checkpoint")
    result = json.loads(raw)
    if not isinstance(result, dict) or result.get("status") == "error":
        raise checkpoint_error(result)
    result = result.get("data", result)
    if not isinstance(result, dict):
        raise ValueError("invalid checkpoint")
    return result


def private_folder(path):
    if fcntl is not None:
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
    else:
        from qorqut_system import private_files
        private_files.make_private_directory(path, parents=True)


def private_size(path):
    """``(size, readable by another account)``."""
    if fcntl is not None:
        info = path.stat()
        return info.st_size, bool(info.st_mode & 0o077)
    from qorqut_system import private_files
    info = private_files.stat_entry(path.parent, path.name)
    return info.st_size, not private_files.is_private(info)


@contextmanager
def activity_lock(path):
    lock = path.with_suffix(".lock")
    if not safe_path(lock):
        raise ValueError("unsafe activity lock")
    handle = os.open(lock, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        if fcntl is not None:
            fcntl.flock(handle, fcntl.LOCK_EX)
            yield
        else:
            from qorqut_system import locks
            with locks.held(handle):
                yield
    finally:
        os.close(handle)


def read_activity(path):
    return json.loads(path.read_text()) if safe_path(path) and path.is_file() and path.stat().st_size <= 8192 else {}


def read_used(path):
    try:
        if not safe_path(path) or not path.is_file() or path.stat().st_size > REGISTRATION_BYTES:
            return {}
        value = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _publish(path, value, *durable):
    """Write ``value``, after the ``(path, content)`` pairs, unless a newer hook has replaced the observation."""
    with activity_lock(path):
        if read_activity(path).get("sequence") != value["sequence"]:
            return False
        for target, content in durable:
            write_state(target, content, durable=True)
        write_state(path, value)
        return True


def checkpoint_stop(hook, registration, path, value, *, post=checkpoint_post):
    state = value.get("checkpoint", {})
    if (state.get("protocol") != 1 or state.get("turn_id") != hook.get("turn_id")
            or type(hook.get("stop_hook_active")) is not bool):
        return {}
    try:
        # A separate durable file: later action hooks never replace the spent receipt with a non-durable one.
        receipt_path = path.with_suffix(".checkpoint.json")
        with activity_lock(path):
            if read_activity(path).get("sequence") != value["sequence"]:
                return {}
            saved = checkpoint_receipt(receipt_path)
            spent = saved.get("root_turn_id") == state["root_turn_id"]
            allow = not (spent or state.get("spent") or hook["stop_hook_active"])
            state["spent"] = True
            state["checked_at"] = time.time()
            receipt = {"registration_id": registration["registration_id"], "session_id": hook["session_id"],
                       "root_turn_id": state["root_turn_id"], "turn_id": hook["turn_id"],
                       "claim_id": saved.get("claim_id") if spent else str(uuid.uuid4()),
                       "continuation": saved.get("continuation") if spent else None,
                       "continuation_sha256": saved.get("continuation_sha256") if spent else None}
            write_state(receipt_path, receipt, durable=True)  # spent locally before the service's episode claim
            write_state(path, value)
        bound = {}
        try:
            binding = json.loads(Path(registration["workspace"], ".qorqut/session-binding.json").read_text())
            if (binding["registration_id"] == registration["registration_id"]
                    and binding["session_id"] == hook["session_id"] and type(binding["generation"]) is int):
                bound["binding_generation"] = binding["generation"]
        except (OSError, ValueError, KeyError):
            pass
        result = post(registration, {**bound, "registration_id": registration["registration_id"],
            "session_id": hook["session_id"], "turn_id": hook["turn_id"], "allow_correction": allow,
            "claim_id": receipt["claim_id"] if allow else None})
        state["state"] = result.get("state", "checked")
        reason = result.get("correction")
        if allow and isinstance(reason, str) and reason.strip() and len(reason) <= 2500:
            registration_path = Path(registration["workspace"]) / ".qorqut/registration.json"
            policy = agentic_policy(registration_path)
            reason = policy.completion_wrapper(policy.from_prepared(registration_path), reason)
            state["state"] = "correction_sent"
            state.pop("ended", None)
            state["continuation"] = receipt["continuation"] = reason
            return {"decision": "block", "reason": reason} if _publish(path, value, (receipt_path, receipt)) else {}
    except (OSError, ValueError, TypeError, KeyError):
        state["state"] = "unavailable"
    _publish(path, value)
    return {}


def checkpoint_receipt(path):
    if not safe_path(path):
        raise ValueError("unsafe checkpoint receipt")
    if not path.exists():
        return {}
    size, exposed = private_size(path)
    receipt = None if exposed or size > 4096 else json.loads(path.read_text())
    if not isinstance(receipt, dict):
        raise ValueError("invalid checkpoint receipt")
    return receipt


# Note tools own every file under <operations>/projects/<slug>(/subprojects/<slug>)*/notes; only .md notes live there.
NOTE_PATH_KEYS = {"Write": "file_path", "Edit": "file_path", "MultiEdit": "file_path", "NotebookEdit": "notebook_path"}
APPLY_PATCH = "apply_patch"
PATCH_HEADERS = ("*** Add File: ", "*** Update File: ", "*** Delete File: ", "*** Move to: ")
SHELL_TOOLS = frozenset({"Bash", "shell", "local_shell", "exec", "exec_command", "unified_exec", "write_stdin"})
NOTES_SCAN_ENTRIES = 2000
NOTES_PROJECT_ENTRIES = 2000
NOTES_SCAN_PENDING = 8
NOTES_REPORT_PATHS = 20  # as the service accepts
NOTES_FLARE_TIMEOUT = 1
NOTES_PATH_LIMIT = 4096
NOTES_REPORT_BYTES = 100 * 1024  # a report is one argument of the detached helper
MOVED_FILES = ".runtime/moved-files.json"
MOVED_FILES_BYTES = 512 * 1024


def _notes_operations(registration):
    workspace = Path(registration["workspace"])
    if not workspace.is_absolute() or workspace.parent.name != "agents":
        raise ValueError("invalid agent workspace")
    return workspace.parent.parent.resolve()


def _notes_root(target, operations):
    try:
        parts = target.relative_to(operations / "projects").parts
    except ValueError:
        return None
    if len(parts) < 3:
        return None
    index = 1
    while index + 1 < len(parts) and parts[index] == "subprojects":
        index += 2
    if index + 1 >= len(parts) or parts[index] != "notes":
        return None
    return operations.joinpath("projects", *parts[:index + 1])


def _walk(pending):
    """Entries of the folders popped from ``pending``, which the caller extends to descend."""
    while pending:
        try:
            with os.scandir(pending.pop()) as entries:
                yield from entries
        except OSError:
            continue


def _notes_projects(operations):
    roots, pending, checked = [], [operations / "projects"], 0
    for entry in _walk(pending):
        try:
            if not entry.is_dir(follow_symlinks=False):
                continue
            checked += 1  # bounds projects, not their files
            if checked > NOTES_PROJECT_ENTRIES:
                break
            for name, found in (("notes", roots), ("subprojects", pending)):
                child = Path(entry.path) / name
                if child.is_dir() and not child.is_symlink():
                    found.append(child)
        except OSError:
            continue
    return sorted(roots)


def _against_cwd(hook, name):
    target, cwd = Path(name), hook.get("cwd")
    if target.is_absolute():
        return target
    return Path(cwd) / target if isinstance(cwd, str) and cwd else None


def _notes_writes(hook, operations):
    """``(target, notes root)`` of each file this tool call writes inside a notes folder."""
    tool, tool_input = hook.get("tool_name"), hook.get("tool_input")
    if tool in NOTE_PATH_KEYS:
        name = _first_text(tool_input, NOTE_PATH_KEYS[tool], "path") if isinstance(tool_input, dict) else None
        names = [name] if name else []
    elif tool == APPLY_PATCH:
        values = [tool_input]
        if isinstance(tool_input, dict):
            values = [tool_input.get(key) for key in ("input", "patch", "command")]
            # {"command": ["apply_patch", "*** Begin Patch..."]}
            values = [v[-1] if isinstance(v, list) and len(v) >= 2 and v[0] == APPLY_PATCH else v for v in values]
        text = next((value for value in values if isinstance(value, str)), "")
        names = [name for line in text.splitlines() for header in PATCH_HEADERS
                 if line.startswith(header) and (name := line[len(header):].strip())]
    else:
        return []
    found = []
    for name in names:
        try:
            target = _against_cwd(hook, name)
            if target is None:
                continue
            target = Path(os.path.abspath(target))
            physical = target.resolve()
        except (OSError, RuntimeError, ValueError):
            continue
        root = _notes_root(target, operations)
        if root is None:
            target, root = physical, _notes_root(physical, operations)
        if root is not None:
            found.append((target, root))
    return found


def _notes_denial(writes):
    lines = []
    for target, root in writes[:5]:
        if target.suffix != ".md":
            moved = root.parent / "work" / target.relative_to(root)
            guide = f"the project's `work/` folder holds it, same layout: `{moved}`"
        elif target.exists():
            guide = ("`notes_update` (edits or append) if it is a registered note, `notes_register` if it is an "
                     "unregistered file")
        else:
            guide = "`notes_create` (with `folder`) for a new note"
        lines.append(f"`{target}`: {guide}.")
    if len(writes) > 5:
        lines.append(f"and {len(writes) - 5} more files")
    return _deny("Not written. A project's notes folder holds registered `.md` notes only, managed with the note "
                 "tools, never Write, Edit, MultiEdit, NotebookEdit or apply_patch; every other file belongs in the "
                 "project's `work/` folder. " + " ".join(lines))


def _notes_scan(roots, started):
    """Files under ``roots`` changed after ``started`` (epoch seconds); ctime covers a move that keeps mtime."""
    found, pending = [], roots[::-1]
    for checked, entry in enumerate(_walk(pending)):
        if checked >= NOTES_SCAN_ENTRIES:
            break
        try:
            if entry.is_dir(follow_symlinks=False):
                pending.append(Path(entry.path))
            elif entry.is_file(follow_symlinks=False) or entry.is_symlink():
                info = entry.stat(follow_symlinks=False)
                if max(info.st_mtime, info.st_ctime) > started:
                    found.append(Path(entry.path))
        except OSError:
            continue
    return found


def _notes_report(found, event):
    names = ", ".join(f"`{path}`" for path in found[:NOTES_REPORT_PATHS])
    if len(found) > NOTES_REPORT_PATHS:
        names += f", and {len(found) - NOTES_REPORT_PATHS} more"
    parts = ["A project's notes folder holds registered `.md` notes only, managed with the note tools, never "
             "the shell; every other file belongs in the project's `work/` folder. Since this command started, "
             f"these files in one are new or changed: {names}."]
    markdown = {path.suffix == ".md" for path in found}
    if True in markdown:
        parts.append("Register an existing `.md` with notes_register, edit a registered note with notes_update "
                     "(edits or append), and create one with notes_create (folder for a subfolder).")
    if False in markdown:
        parts.append("Move the other files under the project's `work/` folder, same layout.")
    parts.append("Qorqbot reports this for the Learning Applier's review.")
    return {"hookSpecificOutput": {"hookEventName": event, "additionalContext": " ".join(parts)}}


def _notes_reports(registration, session_id, operations, roots, found):
    reports = []
    for root in roots:
        paths = []
        for value in sorted(f"notes/{path.relative_to(root).as_posix()}" for path in found if root in path.parents):
            if (len(paths) < NOTES_REPORT_PATHS and len(value) <= NOTES_PATH_LIMIT and len(json.dumps(
                    [*paths, value], ensure_ascii=False).encode("utf-8", "surrogateescape")) <= NOTES_REPORT_BYTES):
                paths.append(value)
        if paths:
            reports.append({"registration_id": registration.get("registration_id"), "session_id": session_id,
                            "action": "notes-written",
                            "project_folder": root.parent.relative_to(operations).as_posix(), "paths": paths})
    return reports


def notes_enforcement(hook, registration, previous, value, session_id, tool_id, *, now=None):
    """``(output, reports)``: a refusal or the report of shell-written notes, and the flare payloads for the service.
    ``value['notes_scan']`` receives the start times of the pending shell commands."""
    operations = _notes_operations(registration)
    scans = previous.get("notes_scan")
    scans = {key: stamp for key, stamp in scans.items() if isinstance(key, str) and isinstance(stamp, (int, float))
             and not isinstance(stamp, bool)} if isinstance(scans, dict) else {}
    tool, event = hook.get("tool_name"), hook.get("hook_event_name")
    shell, started = tool in SHELL_TOOLS, None
    if shell and event == "PreToolUse" and isinstance(tool_id, str) and tool_id:
        scans[tool_id] = time.time() if now is None else now
    elif shell and event in FINISHED and isinstance(tool_id, str):
        started = scans.pop(tool_id, None)
    value["notes_scan"] = dict(list(scans.items())[-NOTES_SCAN_PENDING:])
    if event == "PreToolUse" and not shell:
        if writes := _notes_writes(hook, operations):
            return _notes_denial(writes), ()
    elif started is not None:
        roots = _notes_projects(operations)
        if found := _notes_scan(roots, started):
            return _notes_report(found, event), _notes_reports(registration, session_id, operations, roots, found)
    return None, ()


def moved_file_redirect(hook, registration, runtime):
    """A denial pointing a read of a moved file (one hop, inside operations) to its new place, or None."""
    tool, tool_input = hook.get("tool_name"), hook.get("tool_input")
    if hook.get("hook_event_name") != "PreToolUse" or not isinstance(tool, str) or not isinstance(tool_input, dict):
        return None
    if runtime == "claude-code":
        value = _first_text(tool_input, "file_path") if tool == "Read" else None
    else:
        value = _first_text(tool_input, "file_path", "path") if tool.lower().startswith(("read", "view")) else None
    if value is None:
        return None
    try:
        operations = _notes_operations(registration)
        target = _against_cwd(hook, value)
        if target is None:
            return None
        target = target.resolve()
        relative = target.relative_to(operations).as_posix()
    except (KeyError, TypeError, OSError, RuntimeError, ValueError):
        return None
    if target.exists():
        return None
    try:
        path = operations / MOVED_FILES
        if not safe_path(path) or not path.is_file():
            return None
        with path.open("rb") as stream:
            raw = stream.read(MOVED_FILES_BYTES + 1)
        if len(raw) > MOVED_FILES_BYTES:
            return None
        document = json.loads(raw)
    except (OSError, ValueError):
        return None

    def inside(name):
        return (isinstance(name, str) and bool(name) and "\\" not in name and not Path(name).is_absolute()
                and all(part not in ("", ".", "..") for part in name.split("/")))

    if (not isinstance(document, dict) or type(document.get("schema_version")) is not int
            or document["schema_version"] != 1):
        return None
    moves = document.get("moves")
    if not isinstance(moves, list) or not all(
            isinstance(move, dict) and inside(move.get("from")) and inside(move.get("to")) for move in moves):
        return None
    destination = next((move["to"] for move in moves if move["from"] == relative), None)
    if destination is None:
        return None
    try:
        moved = (operations / destination).resolve()
    except (OSError, RuntimeError, ValueError):
        return None
    return _deny(f"This file moved to {moved}; read it there.") if operations in moved.parents else None


def notes_flare(registration_path, runtime, reports):
    for report in reports:
        try:
            import subprocess
            from qorqut_system import processes
            processes.start_in_background(
                [sys.executable, "-I", str(Path(__file__).resolve()), "--registration", str(registration_path),
                 "--runtime", runtime, "--notes-flare", json.dumps(report, ensure_ascii=False)],
                outlive_caller=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                close_fds=True)
        except Exception:
            pass


def _prepared(path, invalid="invalid registration"):
    """The registration read from its own prepared workspace, and that workspace."""
    if not safe_path(path) or path.stat().st_size > REGISTRATION_BYTES:
        raise ValueError(invalid)
    registration = json.loads(path.read_text())
    workspace = Path(registration["workspace"])
    if not workspace.is_absolute() or path != workspace / ".qorqut/registration.json":
        raise ValueError("workspace mismatch")
    return registration, workspace


def notes_flare_main(registration_path, payload, *, post=checkpoint_post):
    try:
        registration, _ = _prepared(registration_path)
        post(registration, json.loads(payload), route="/api/agent/attention-hook", timeout=NOTES_FLARE_TIMEOUT)
    except Exception:
        pass


def _host_identity():
    if sys.platform == "darwin":
        from qorqut import process_info as processes
    elif FOLDER_FLAGS:
        return ((PROC_ROOT / "sys/kernel/random/boot_id").read_text().strip(),
                str((PROC_ROOT / "self/ns/pid").readlink()))
    else:
        from qorqut_system import processes
    return processes.boot_id(), processes.namespace_id()


def record(hook, registration_path, runtime, *, now=None):
    now = time.time() if now is None else now
    event = hook.get("hook_event_name")
    if event not in PHASES:
        return {}
    session_id = str(uuid.UUID(hook["session_id"]))
    registration, workspace = _prepared(registration_path)
    cwd_matches = Path(hook.get("cwd", "")).resolve() == workspace.resolve()
    directory = workspace / ".qorqut/activity"
    if not safe_path(directory):
        raise ValueError("unsafe directory")
    private_folder(directory)
    path = directory / (session_id + ".json")
    with activity_lock(path):
        previous = read_activity(path)
        owner = session_owner(runtime, session_id)
        boot_id, pid_namespace = _host_identity()
        bound = {"agent_id": registration.get("agent_id"), "registration_id": registration.get("registration_id"),
                 "session_id": session_id, "runtime": runtime, "owner": owner, "boot_id": boot_id,
                 "pid_namespace": pid_namespace}
        # A changed cwd is trusted only for this registration's still-live bound Claude session.
        if not cwd_matches and not (
                runtime == "claude-code" and isinstance(previous, dict) and isinstance(owner, str) and owner
                and previous.get("state") in ("idle", "running")
                and all(previous.get(key) == expected for key, expected in bound.items()) and owner_alive(owner)):
            raise ValueError("workspace mismatch")
        state = "offline" if event == "SessionEnd" else PHASES[event] if owner else "unknown"
        value = {"agent_id": registration["agent_id"], "registration_id": registration["registration_id"],
                 "session_id": session_id, "runtime": runtime, "state": state, "owner": owner,
                 "boot_id": boot_id, "pid_namespace": pid_namespace, "activity_at": now,
                 "sequence": max(time.time_ns(), previous.get("sequence", 0) + 1),
                 "reminder_at": previous.get("reminder_at", now)}
        genuine = previous.get("genuine_tool_activity")
        tool_id = hook.get("tool_use_id")
        if (owner and event in FINISHED and not hook.get("agent_id") and not hook.get("parent_session_id")
                and isinstance(tool_id, str) and 0 < len(tool_id) <= 120
                and not (isinstance(genuine, dict) and genuine.get("tool_id") == tool_id)):
            genuine = {"tool_id": tool_id, "at": now}
        if isinstance(genuine, dict):
            value["genuine_tool_activity"] = genuine
        protocols = registration.get("checkpoint_protocol")
        enabled = isinstance(protocols, dict) and protocols.get(runtime) in (1, 2)  # old preparations wrote 2
        if enabled:
            before = previous.get("checkpoint", {})
            receipt = checkpoint_receipt(path.with_suffix(".checkpoint.json"))
            if receipt and receipt.get("root_turn_id") == before.get("root_turn_id"):
                before = {**before, "spent": True, "continuation": receipt.get("continuation"),
                          "continuation_sha256": receipt.get("continuation_sha256")}
            value["checkpoint"] = checkpoint_activity(
                hook, before, runtime, frozenset(_listed(registration, "read_operations")))
            watched = frozenset(
                name for name in _listed(registration, "extension_watched_tools") if isinstance(name, str))
            owner_turn = registration.get("extension_owner_turn") is True
            if watched or owner_turn:
                turn_path = path.with_suffix(".used.json")
                turn = turn_activity(hook, value["checkpoint"], read_used(turn_path), runtime, watched, owner_turn, before)
                if turn is not None:
                    write_state(turn_path, turn)
        feedback = directory / (session_id + ".feedback.json")
        work_at = None
        if safe_path(feedback) and feedback.is_file() and feedback.stat().st_size < 4096:
            work_at = json.loads(feedback.read_text()).get("work_updated_at")
        try:
            output, reports = notes_enforcement(hook, registration, previous, value, session_id,
                tool_id or hook.get("tool_call_id") or hook.get("call_id"), now=now)
        except Exception:
            output, reports = None, ()
        if not output:
            try:
                output = moved_file_redirect(hook, registration, runtime) or {}
            except Exception:
                output = {}
        policy = agentic_policy(registration_path)
        if not output and policy.activity_reminder_due(checkpoint_enabled=enabled, event=event, state=state,
                now=now, reminder_at=value["reminder_at"], work_at=work_at):
            value["reminder_at"] = now
            output = {"hookSpecificOutput": {"hookEventName": event,
                      "additionalContext": policy.from_prepared(registration_path).render("activity-reminder")}}
        write_state(path, value)
    if reports:
        notes_flare(registration_path, runtime, reports)
    if enabled and owner and event == "Stop":
        native = hook if runtime == "codex" else {**hook, "turn_id": value["checkpoint"].get("turn_id")}
        output = checkpoint_stop(native, registration, path, value)
    return output


CONNECTOR_READS = frozenset("get list search read find fetch query lookup view describe check count".split())
CONNECTOR_CHANGES = frozenset(("create send update delete remove write reply forward add set edit modify move archive "
    "cancel invite share upload publish insert apply approve reject run execute").split())
CONNECTOR_UNCHECKED = ("Qorqbot couldn't confirm the owner's approval, so this connector action was blocked. "
                       "Try again in a moment.")


def connector_is_read(tool_name):
    """Only a plainly reading name passes, so a new or unusual tool is gated."""
    name = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", tool_name.rsplit("__", 1)[-1]).lower()
    words = re.findall("[a-z0-9]+", name)
    return bool(words) and words[0] in CONNECTOR_READS and not CONNECTOR_CHANGES.intersection(words)


def connector_gate(hook, registration_path, post=checkpoint_post):
    """None lets the call continue; anything uncertain refuses it before the hook's timeout would allow it."""
    tool = hook.get("tool_name")
    if not isinstance(tool, str) or not tool.startswith("mcp__claude_ai_") or connector_is_read(tool):
        return None
    try:
        registration = json.loads(Path(registration_path).read_text())
        result = post(registration, {"registration_id": registration["registration_id"],
                                     "session_id": hook["session_id"], "tool_name": tool,
                                     "tool_input": hook["tool_input"]},
                      route="/api/agent/connector-gate", timeout=CONNECTOR_TIMEOUT)
    except Exception:
        return _deny(CONNECTOR_UNCHECKED)
    if result.get("decision") == "allow":
        return None
    reason = result.get("reason")
    return _deny(reason if isinstance(reason, str) and reason else CONNECTOR_UNCHECKED)


def connector_main(registration_path):
    try:
        output = connector_gate(json.loads(sys.stdin.read(HOOK_BYTES)), registration_path)
    except Exception:
        output = _deny(CONNECTOR_UNCHECKED)
    if output:
        sys.stdout.write(_line(output))


SKILL_GATE_PREFIX = "mcp__qorqut__"
SKILL_GATE_ROUNDS = 3  # refusal rounds per skill and conversation, then calls pass
SKILL_GATE_ROUND_SECONDS = 10  # refusals this close to a round's first one (a parallel batch) are that round
SKILL_GATE_RECORD_BYTES = 64 * 1024


def skill_gate_record_path(workspace, session_id):
    return Path(workspace) / ".qorqut/skill-reads" / (_sha256(session_id) + ".json")


def _skill_gate_setup(hook, registration_path):
    session = hook.get("session_id")
    if not isinstance(session, str) or not 0 < len(session) <= 200:
        raise ValueError("session")
    registration, workspace = _prepared(Path(registration_path), "registration")
    return registration, workspace, skill_gate_record_path(workspace, session)


def skill_gate_save(path, value):
    if len(json.dumps(value, separators=(",", ":"))) <= SKILL_GATE_RECORD_BYTES:
        write_state(path, value)


@contextmanager
def skill_gate_record(path):
    """Lock and yield this conversation's ``{'read': [...], 'refusals': {...}}``."""
    if not safe_path(path.parent):
        raise ValueError("unsafe directory")
    private_folder(path.parent)
    with activity_lock(path):
        value = {}
        if safe_path(path) and path.exists():
            value = None if path.stat().st_size > SKILL_GATE_RECORD_BYTES else json.loads(path.read_text())
            if not isinstance(value, dict):
                raise ValueError("record")
        yield value


def skill_gate_read(hook, registration_path):
    """Record a successful Skill call as read; ``plugin:name`` counts as ``name``."""
    response, tool_input = hook.get("tool_response"), hook.get("tool_input")
    if hook.get("tool_name") != "Skill" or isinstance(response, dict) and response.get("success") is False:
        return
    name = tool_input.get("skill") if isinstance(tool_input, dict) else None
    if not isinstance(name, str):
        return
    name = name.strip().lstrip("/").rsplit(":", 1)[-1]
    if not name or len(name) > 200:
        return
    path = _skill_gate_setup(hook, registration_path)[2]
    with skill_gate_record(path) as record:
        read = _listed(record, "read")
        if name not in read:
            record["read"] = [*read, name][-200:]
            skill_gate_save(path, record)


def skill_gate_operations(operation, tool_input):
    if operation != "operations_batch":
        return [operation]
    entries = tool_input.get("operations") if isinstance(tool_input, dict) else None
    if not isinstance(entries, list):
        return []
    return list(dict.fromkeys(entry["operation"] for entry in entries[:100]
                              if isinstance(entry, dict) and isinstance(entry.get("operation"), str)))


def _round_blocks(entry, now):
    """Advance one unread skill's refusal rounds; True refuses the call."""
    count, started = entry.get("rounds", 0), entry.get("round_at")
    if not isinstance(count, int) or not isinstance(started, (int, float, type(None))):
        count, started = SKILL_GATE_ROUNDS, None  # a record this code did not write: let the call through
    if entry.get("released_at") is not None:
        passed = entry.get("passed")
        entry["passed"] = passed + 1 if isinstance(passed, int) else 1
    elif started is not None and 0 <= now - started < SKILL_GATE_ROUND_SECONDS:
        return True
    elif count >= SKILL_GATE_ROUNDS:
        entry.update(released_at=now, passed=1)
    else:
        entry.update(rounds=count + 1, round_at=now)
        return True
    return False


def skill_gate(hook, registration_path, *, now=None):
    """None lets the call continue; only a Qorqut tool covered by an unread listed skill is refused."""
    tool = hook.get("tool_name")
    if (hook.get("hook_event_name") != "PreToolUse" or not isinstance(tool, str)
            or not tool.startswith(SKILL_GATE_PREFIX) or not (operation := tool[len(SKILL_GATE_PREFIX):])):
        return None
    registration, workspace, path = _skill_gate_setup(hook, registration_path)
    policy = agentic_policy(registration_path)
    tool_input = hook.get("tool_input")
    # Only the prepared policy exempts a lookup; a batch still checks its inner calls.
    ungated = getattr(policy, "SKILL_GATE_UNGATED", None)
    if (operation != "operations_batch" and isinstance(tool_input, dict) and isinstance(ungated, frozenset)
            and operation in ungated):
        return None
    # For Ordubashy the first-conversation skills count as loaded: a wrong refusal costs more than a missed one.
    loaded = ((*policy.ALWAYS_SKILLS, *policy.FIRST_CONVERSATION_SKILLS)
              if registration.get("operational_intake_enabled") is True else ())
    listed = policy.skill_gate_map(workspace, "claude-code", loaded)
    checks = [(name, covering) for name in skill_gate_operations(operation, tool_input) if (covering := sorted(
        {skill for pattern, skill in listed if policy.skill_gate_covers(pattern, name)}))]
    if not checks:
        return None
    now = time.time() if now is None else now
    refused = None
    with skill_gate_record(path) as record:
        before = json.dumps(record, sort_keys=True)
        read = _listed(record, "read")
        rounds = record.get("refusals") if isinstance(record.get("refusals"), dict) else {}
        for name, covering in checks:
            blocking = []
            for skill in covering:
                if skill not in read:
                    entry = rounds.get(skill) if isinstance(rounds.get(skill), dict) else {}
                    if _round_blocks(entry, now):
                        blocking.append(skill)
                    rounds[skill] = entry
            if blocking:
                refused = name, blocking  # a batch is refused at its first such call
                break
        if rounds:
            record["refusals"] = rounds
        if json.dumps(record, sort_keys=True) != before:
            skill_gate_save(path, record)
    if not refused:
        return None
    try:
        messages = policy.from_prepared(registration_path)
    except Exception:
        messages = None  # the built-in wording
    return _deny(policy.skill_gate_refusal(messages, *refused))


def skill_gate_main(registration_path):
    """Any fault lets the call continue."""
    try:
        raw = sys.stdin.read(HOOK_BYTES + 1)
        if len(raw) > HOOK_BYTES:
            return
        hook = json.loads(raw)
        if not isinstance(hook, dict):
            return
        if hook.get("hook_event_name") == "PostToolUse":
            skill_gate_read(hook, registration_path)
        elif output := skill_gate(hook, registration_path):
            sys.stdout.write(_line(output))
    except Exception:
        pass


def handoff_closes(hook):
    """Whether this call, alone or in a batch, filed the handoff its conversation is closed for
    (``domains/compaction_handoff.py``). A refused filing, and one nobody asked for, closes nothing."""
    tool, blocks = hook.get("tool_name"), hook.get("tool_response")
    if (hook.get("hook_event_name") != "PostToolUse" or not isinstance(tool, str)
            or HANDOFF not in skill_gate_operations(operation_name(tool), hook.get("tool_input"))):
        return False
    for block in blocks if isinstance(blocks, list) else ():
        try:
            data = json.loads(block["text"])["data"]
            rows = (data["results"] if operation_name(tool) != HANDOFF
                    else [{"operation": HANDOFF, "result": {"data": data}}])
            if any(row["operation"] == HANDOFF
                   and (row.get("result", {}).get("data") or {}).get("closes_conversation") is True for row in rows):
                return True
        except (KeyError, TypeError, ValueError, AttributeError):
            continue
    return False


def reply(output):
    sys.stdout.write(_line(output))
    sys.stdout.flush()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--registration", type=Path, required=True)
    parser.add_argument("--runtime", choices=("claude-code", "codex"), required=True)
    parser.add_argument("--connector-gate", action="store_true")
    parser.add_argument("--skill-gate", action="store_true")
    parser.add_argument("--notes-flare")
    args = parser.parse_args()
    if args.notes_flare:
        return notes_flare_main(args.registration, args.notes_flare)
    if args.connector_gate:
        return connector_main(args.registration)
    if args.skill_gate:
        return skill_gate_main(args.registration)
    output = {}
    try:
        raw = sys.stdin.read(HOOK_BYTES + 1)
        if len(raw) > HOOK_BYTES:
            raise ValueError("oversized hook")
        hook = json.loads(raw)
        output = record(hook, args.registration, args.runtime)
        specific = output.get("hookSpecificOutput") if isinstance(output, dict) else None
        # A pending background delivery stays for the next event after a refusal, which outranks it, and for the next
        # conversation when this one is over (only Claude Code ends the turn here).
        if isinstance(specific, dict) and specific.get("permissionDecision") == "deny":
            return reply(output)
        if args.runtime == "claude-code" and handoff_closes(hook):
            return reply({"continue": False, "stopReason": "Handoff filed"})
        if os.environ.get("QORQUT_INSTALLATION_CONFIG"):  # without it `emit` has nothing to deliver
            try:
                from qorqut.bootstrap.activity_context import emit
            except ImportError:
                pass  # historical standalone installs still record activity
            else:
                if emit(hook, args.registration, args.runtime, output, sys.stdout):
                    return
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        pass
    reply(output)


if __name__ == "__main__":
    main()
