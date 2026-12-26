"""Standalone observation hook. Record locally; never invoke a model.

The installed helper runs this module without importing project preparation.
Linux uses the standard library; macOS uses the installed process helper and psutil. The report about files that a
command wrote is started through the installed system layer on every system.
Windows reads a file's privacy, its boot identity and its locks through the installed system layer, because a plain
stat there says nothing about who may read the file and it keeps no /proc. Every system starts the detached notes
reporter through that layer, which is loaded only when there is a report.
The shared service samples these small files once per minute.
"""
import argparse
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import sys
import time
import uuid

# Every tool call starts this program again, so what only some of them use is imported where it is used.

try:
    import fcntl
except ImportError:          # Windows takes the installed layer's lock, the same lock the server takes
    fcntl = None

PROC_ROOT = Path('/proc')
FOLDER_FLAGS = getattr(os, 'O_DIRECTORY', 0)   # a folder opened by its handle; Windows has no such flag
CONNECTOR_TIMEOUT = 20
# Leave room within the native three-second timeout for process startup, local
# recording, output, and a durable receipt. All attention requests share this.
ATTENTION_SECONDS = 2.0
OUTPUT_RESERVE = .1
PHASES = {'SessionStart':'idle','UserPromptSubmit':'running','PreToolUse':'running',
    'PostToolUse':'running','PostToolUseFailure':'running','PermissionRequest':'idle',
    'Stop':'idle','Interrupt':'idle','SessionEnd':'offline'}
class CheckpointError(ValueError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


_EXPECTED_CHECKPOINT = {"validation_error", "forbidden", "permission_denied",
    "inactive_agent", "invalid_credential", "missing_credential",
    "maintenance", "busy", "inbox_session_superseded"}


def checkpoint_error(payload):
    """Map a service error body to an expected code; a revoked registration is a stale credential."""
    error = payload.get('error', {}) if isinstance(payload, dict) else {}
    code = error.get('code') if isinstance(error, dict) else None
    code = 'invalid_credential' if code == 'unauthenticated' else code
    return CheckpointError(code if code in _EXPECTED_CHECKPOINT else 'checkpoint_unavailable')


def agentic_policy(registration_path):
    import importlib.util
    path = Path(registration_path).parent / 'agentic-instructions.py'
    if path.is_symlink() or any(parent.is_symlink() for parent in path.parents):
        raise ValueError('Agentic hook helper cannot be a symlink')
    spec = importlib.util.spec_from_file_location('prepared_agentic_instructions', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module

ACTIONS = frozenset({'PreToolUse', 'PostToolUse', 'PostToolUseFailure'})
# Record saves that answer a completion reminder never make the turn dirty again,
# including action recording, correction and withdrawal.
BOOKKEEPING = frozenset({'agent_work_update', 'inbox_acknowledge', 'inbox_resolve', 'tasks_comment', 'tasks_update',
    'notes_create', 'notes_update', 'operations_describe', 'agents_message_recipients',
    'actions_record', 'actions_correct', 'actions_withdraw'})
HANDOFF = 'compaction_handoff_file'
# Claude native tools that neither edit files nor run commands; subagent tools report their own hooks.
CLAUDE_READS = frozenset({'Read', 'Glob', 'Grep', 'LS', 'NotebookRead', 'WebFetch', 'WebSearch', 'ToolSearch',
    'TodoWrite', 'Skill', 'Monitor', 'Agent', 'Task', 'TaskOutput', 'BashOutput', 'KillShell', 'TaskStop',
    'ListMcpResourcesTool', 'ReadMcpResourceTool', 'AskUserQuestion', 'EnterPlanMode', 'ExitPlanMode'})


def operation_name(tool):
    """The operation a reported tool name calls: its last part, whether the parts are joined by ``__`` or by ``.``."""
    return tool.replace('.', '__').rsplit('__', 1)[-1]


def substantive(tool, arguments=None, reads=frozenset()):
    """Whether one tool or batch entry changes work; reads come from the prepared registration."""
    operation = operation_name(tool)
    if not operation or tool in CLAUDE_READS or operation in reads or operation.endswith(('_get', '_list', '_describe')):
        return False
    if operation == 'notes_create' and isinstance(arguments, dict) and 'target_project_id' in arguments:
        return True  # A Project note is work; only the old private notes were bookkeeping.
    return operation not in BOOKKEEPING


def safe_path(path):
    return not path.is_symlink() and not any(p.is_symlink() for p in path.parents)


def process_identity(pid):
    try:
        if sys.platform == 'darwin':
            from qorqut.process_info import pid_identity
            return pid_identity(pid)
        fields=(PROC_ROOT/str(pid)/'stat').read_text().rsplit(')',1)[1].split()
        return None if fields[0]=='Z' else f'{pid}:{fields[19]}'
    except (OSError,IndexError):
        return None


def owner_alive(owner):
    parts=owner.split(':')
    if len(parts) not in {2,5} or not all(p.isascii() and p.isdigit() for p in parts):
        return False
    if process_identity(int(parts[0]))!=':'.join(parts[:2]):
        return False
    if len(parts)==2:
        return True
    if sys.platform == 'darwin':
        return False  # Open files do not prove a shared app-server thread's held lock.
    pid,_,fd,device,inode=parts
    try:
        current=(PROC_ROOT/pid/'fd'/fd).stat()
        if (current.st_dev,current.st_ino)!=(int(device),int(inode)):
            return False
        for line in (PROC_ROOT/pid/'fdinfo'/fd).read_text().splitlines():
            fields=line.split()
            if fields[:1]==['lock:'] and fields[2:6]==['FLOCK','ADVISORY','WRITE',pid]:
                major,minor,locked_inode=fields[6].split(':')
                return (int(major,16),int(minor,16),int(locked_inode))==(os.major(current.st_dev),os.minor(current.st_dev),current.st_ino)
    except (OSError,ValueError,IndexError):
        pass
    return False


def session_owner(runtime, session_id):
    pid=os.getppid()
    for _ in range(14):
        try:
            process=PROC_ROOT/str(pid)
            if sys.platform == 'darwin':
                from qorqut import process_info
                observed_start=process_info.start_token(pid)
                executable=process_info.exe(pid)
                argv=process_info.cmdline(pid)
                if process_info.start_token(pid)!=observed_start:
                    raise ProcessLookupError(pid)
            else:
                executable=Path(str((process/'exe').readlink()).removesuffix(' (deleted)'))
                argv=[v.decode(errors='replace') for v in (process/'cmdline').read_bytes().split(b'\0') if v]
            codex=runtime=='codex' and executable.name=='codex'
            # npm's native Linux build is named claude.exe, including retained
            # processes whose executable was deleted during an npm update.
            claude=runtime=='claude-code' and (executable.name in {'claude','claude.exe'} or
                '/claude/versions/' in str(executable) or any('/@anthropic-ai/claude-code/cli.js' in a for a in argv[:3]))
            if codex and 'app-server' in argv:
                if sys.platform == 'darwin':
                    return None
                home=Path(os.environ.get('CODEX_HOME',str(Path.home()/'.codex'))).expanduser().resolve()
                expected=home/'thread-writer-locks'/(session_id+'.lock')
                for fd in (process/'fd').iterdir():
                    try:
                        if fd.readlink()!=expected: continue
                        stat=fd.stat()
                        owner=f'{process_identity(pid)}:{fd.name}:{stat.st_dev}:{stat.st_ino}'
                        if owner_alive(owner): return owner
                    except OSError:
                        continue
                return None
            if claude or (codex and not {'exec','queue'} & set(argv)):
                identity=process_identity(pid)
                if sys.platform == 'darwin' and identity!=f'{pid}:{observed_start}':
                    raise ProcessLookupError(pid)
                return identity
            if sys.platform == 'darwin':
                pid=process_info.parent_pid(pid)
            else:
                fields=(process/'stat').read_text().rsplit(')',1)[1].split()
                pid=int(fields[1])
            if pid<=1: break
        except (OSError,ValueError,IndexError):
            break
    return None


def write_state(path, value, *, durable=False):
    if not safe_path(path): raise ValueError('unsafe path')
    if fcntl is None:
        # Windows: the installed layer writes the new file beside this one and swaps it in, retrying while another
        # program holds the target open, which a plain os.replace refuses there.
        from qorqut_system import private_files
        from qorqut_system.errors import LayerError
        try:
            private_files.replace_entry(path.parent, path.name,
                json.dumps(value, separators=(',', ':')).encode(), sync=durable)
        except LayerError as problem:
            raise OSError(str(problem)) from None
        return
    import tempfile
    fd,temporary=tempfile.mkstemp(prefix='.activity-',dir=path.parent)
    try:
        with os.fdopen(fd,'w') as stream:
            json.dump(value,stream,separators=(',',':'))
            if durable:
                stream.flush()
                os.fsync(stream.fileno())
        os.replace(temporary,path)
        if durable:
            if FOLDER_FLAGS:
                directory = os.open(path.parent, os.O_RDONLY | FOLDER_FLAGS)
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
            else:
                from qorqut_system import private_files
                private_files.fsync_directory(path.parent)
    finally:
        if os.path.exists(temporary): os.unlink(temporary)


def matches_continuation(prompt, state):
    if not isinstance(prompt,str):
        return False
    digest=state.get('continuation_sha256')
    if digest:
        import hashlib
        return hashlib.sha256(prompt.encode()).hexdigest()==digest
    return bool(state.get('continuation') and prompt==state['continuation'])


# Chat's rule for what is not the owner's own words (``native_chat/projection.py``, ``Projector._user``): Claude's paste
# wrapper is taken off first (``unwrap_claude_paste``); then the client's note about a stopped turn (``_INTERRUPT_RECORD``)
# and text whose first character after leading space opens a tag (``internal_notification``) are not. The tag rule covers the
# application's system marker (nudges, recovery wakes) and the compaction handoff. This file runs with the standard library
# only, so the rule is copied here; a test compares both copies over many inputs.
CLAUDE_PASTE = re.compile(r'\s*<pasted_content id="([0-9a-fA-F]+)">\n(.*?)\n</pasted_content id="\1">\s*', re.S)
INTERRUPT_RECORD = re.compile(r"\[Request interrupted by user(?: for tool use)?\]")
OPENING_TAG = re.compile(r"<[A-Za-z].*>", re.S)
# A system input typed behind a marker whose id starts with ``MESSAGE_MARKER_PREFIX`` (native_chat/contracts.py) carries a
# message to the agent: Ordubashy's message to a worker. Its turn is a message turn.
MESSAGE_MARKER = re.compile(r'<qorqut-system-input\s+id="message-[A-Za-z0-9_-]+"')
LEADING_SPACE = " \t\n\r\x0b\x0c"
# Claude Code's menu-only commands (``native_chat/contracts.py`` ``MANAGED_MENU_COMMANDS``, read as ``managed_menu_command``
# reads them). The same test compares these copies.
MANAGED_MENU_COMMANDS = frozenset({'/model', '/resume', '/cost', '/usage', '/status', '/context', '/permissions', '/mcp',
                                   '/memory', '/agents', '/config', '/doctor', '/help', '/clear'})


def owner_prompt(prompt, state, *, runtime='claude-code', ordubashy=False):
    """Whether a submitted prompt is a message from the owner: not a system notice, a nudge, the handoff, the checkpoint
    continuation (``state`` is the session's checkpoint state) or a menu-only command. With
    ``ordubashy`` (a ``stop`` entry's message turn), the inbox nudge that carries Ordubashy's message to a worker
    (``MESSAGE_MARKER``) counts as well."""
    if not isinstance(prompt, str) or matches_continuation(prompt, state or {}):
        return False
    if runtime == 'claude-code':
        match = CLAUDE_PASTE.fullmatch(prompt)
        prompt = match.group(2) if match else prompt
    if ordubashy and MESSAGE_MARKER.match(prompt.lstrip(LEADING_SPACE)):
        return True
    if (not prompt.strip() or INTERRUPT_RECORD.fullmatch(prompt.strip())
            or OPENING_TAG.match(prompt.lstrip(LEADING_SPACE))):
        return False
    words = prompt.split()
    first = words[0].lower()
    return not (first in MANAGED_MENU_COMMANDS and not (first == '/model' and len(words) > 1))


def turn_activity(hook, checkpoint, previous, *, runtime='codex', watched=frozenset(), owner_turn=False, before=None):
    """This root turn's record for the hooks of extensions, as ``{root_turn_id, used[, owner_turn]}``, or ``None`` when it
    does not change. ``used`` holds the watched operations the agent called (named as ``substantive`` reads them); ``owner_turn`` (kept only when asked)
    says whether a message from the owner started the root turn, by ``owner_prompt`` on the prompt with the checkpoint
    state ``before`` it. A new root turn starts a new record; a continuation after a correction keeps the same root turn
    and so the same record. It is kept beside the activity file, which must stay small."""
    event = hook.get('hook_event_name')
    root = checkpoint.get('root_turn_id')
    if event not in {'UserPromptSubmit', 'PreToolUse'} or not root:
        return None
    same = previous.get('root_turn_id') == root
    used = list(previous['used']) if same and isinstance(previous.get('used'), list) else []
    current = {'root_turn_id': root, 'used': used}
    if owner_turn:
        # A turn without a prompt (Claude, started by a notification after a finished Stop) was started by no message.
        current['owner_turn'] = (previous['owner_turn'] if same and isinstance(previous.get('owner_turn'), bool)
                                 else event == 'UserPromptSubmit'
                                 and owner_prompt(hook.get('prompt'), before or {}, runtime=runtime, ordubashy=True))
    tool = hook.get('tool_name')
    if event == 'PreToolUse' and watched and isinstance(tool, str):
        current_turn = True
        if runtime != 'claude-code':
            try:
                current_turn = str(uuid.UUID(hook.get('turn_id'))) == checkpoint.get('turn_id')
            except (ValueError, TypeError, AttributeError):
                current_turn = False  # checkpoint_activity counts no action outside the current turn either.
        if current_turn:
            names = skill_gate_operations(operation_name(tool), hook.get('tool_input'))
            used.extend(name for name in dict.fromkeys(names) if name in watched and name not in used)
    return None if current == previous else current


def checkpoint_activity(hook, previous, *, runtime='codex', reads=frozenset()):
    """Native metadata only; no database/HTTP work on ordinary action hooks."""
    current = dict(previous or {})
    event = hook.get('hook_event_name')
    start = event == 'UserPromptSubmit'
    if runtime == 'claude-code':
        # Claude hooks carry no turn ID: mint one per prompt, or at the first action
        # after a finished Stop (a notification-started turn), and keep it until then.
        start = start or (event in ACTIONS and current.get('ended') is True)
        turn = str(uuid.uuid4()) if start else current.get('turn_id')
    else:
        turn = hook.get('turn_id')
    try:
        turn = str(uuid.UUID(turn))
    except (ValueError, TypeError, AttributeError):
        return current
    if start:
        continued = matches_continuation(hook.get('prompt'),current)
        if current.get('turn_id') != turn and not continued:
            current = {'protocol':1, 'turn_id':turn, 'root_turn_id':turn,
                       'dirty_sequence':0, 'spent':False, 'state':'unobserved'}
        elif continued:
            current['turn_id'] = turn
    if current.get('turn_id') != turn:
        return current
    if event == 'Stop' and runtime == 'claude-code':
        current['ended'] = True  # checkpoint_stop reopens the turn when it sends a correction.
    if event in ACTIONS:
        name = str(hook.get('tool_name', ''))
        tool_input = hook.get('tool_input')
        action = substantive(name, tool_input, reads)
        if operation_name(name) == 'operations_batch':
            entries = tool_input.get('operations') if isinstance(tool_input, dict) else None
            if isinstance(entries,list) and 0 < len(entries) <= 20 and all(isinstance(e,dict) and isinstance(e.get('operation'),str) for e in entries):
                action = any(substantive(entry['operation'], entry.get('arguments'), reads) for entry in entries)
        tool_id = hook.get('tool_use_id')
        pending = list(current.get('pending_tool_ids',[]))
        already_started = bool(tool_id and tool_id in pending)
        # Count an action before it starts, so an explicit review at the end of
        # an ordered batch sees its watermark. The outer PostToolUse must not
        # make that completed bookkeeping dirty again. Never parse source code.
        if action and not already_started:
            current['dirty_sequence'] = min(current['dirty_sequence'] + 1, 2**63 - 1)
        if tool_id and isinstance(tool_id,str) and len(tool_id) <= 200:
            if event == 'PreToolUse':
                current['pending_tool_ids'] = (pending if already_started else pending + [tool_id])[-16:]
            else:
                current['pending_tool_ids'] = [identity for identity in pending if identity != tool_id]
    return current


def checkpoint_post(registration, body, *, route='/api/agent/checkpoint', timeout=10):
    """Bounded stdlib-only native connection; credential/error bodies stay private."""
    from urllib.error import HTTPError
    from urllib.request import Request, HTTPRedirectHandler, build_opener
    from urllib.parse import urlsplit
    class NoRedirects(HTTPRedirectHandler):
        def redirect_request(self, *args, **kwargs):
            return None
    endpoint = urlsplit(registration['service_url'])
    if (endpoint.scheme not in {'http','https'} or not endpoint.hostname or endpoint.username
            or endpoint.password or endpoint.query or endpoint.fragment
            or endpoint.path.rstrip('/') not in {'','/mcp'}):
        raise ValueError('invalid endpoint')
    path = Path(registration['workspace']) / '.qorqut/credential'
    if not safe_path(path):
        raise ValueError('invalid credential')
    size, open_to_others = private_size(path)
    if open_to_others or size > 1024:
        raise ValueError('invalid credential')
    token = path.read_text().strip()
    if not 32 <= len(token) <= 512 or any(c.isspace() for c in token):
        raise ValueError('invalid credential')
    if route not in {'/api/agent/checkpoint', '/api/agent/attention-hook', '/api/agent/connector-gate'}:
        raise ValueError('invalid hook endpoint')
    request = Request(f'{endpoint.scheme}://{endpoint.netloc}{route}',
        data=json.dumps(body).encode(),
        headers={'Authorization':'Bearer '+token,'Content-Type':'application/json'}, method='POST')
    try:
        with build_opener(NoRedirects()).open(request, timeout=timeout) as response:
            raw = response.read(4 * 1024 * 1024 + 1)
    except HTTPError as exc:
        try:
            payload = json.loads(exc.read(16385))
        except (OSError, ValueError, TypeError):
            payload = None
        raise checkpoint_error(payload) from None
    if len(raw) > 4 * 1024 * 1024:
        raise ValueError('oversized checkpoint')
    result = json.loads(raw)
    if not isinstance(result,dict) or result.get('status') == 'error':
        raise checkpoint_error(result)
    result = result.get('data', result)
    if not isinstance(result,dict):
        raise ValueError('invalid checkpoint')
    return result


def private_folder(path):
    """Create a folder the hook keeps its own state in; Windows has to have a private access list written for it."""
    if fcntl is not None:
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
        return
    from qorqut_system import private_files
    private_files.make_private_directory(path, parents=True)


def private_size(path):
    """The file's size, and whether another account may read it, as this system reports it.

    Linux and Mac read the plain stat the hook has always read. Windows keeps no modes and has no ``fcntl`` either, so a
    plain stat cannot say who may read a file: the installed system layer's private files read its access rules instead,
    the same layer the lock comes from."""
    if fcntl is not None:
        info = path.stat()
        return info.st_size, bool(info.st_mode & 0o077)
    from qorqut_system import private_files
    info = private_files.stat_entry(path.parent, path.name)
    return info.st_size, not private_files.is_private(info)


@contextmanager
def _locked(fd):
    """Hold an exclusive lock on the open lock file: ``flock`` here, the layer's own lock on Windows."""
    if fcntl is not None:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
        return
    from qorqut_system import locks
    with locks.held(fd):
        yield


@contextmanager
def activity_lock(path):
    lock = path.with_suffix('.lock')
    if not safe_path(lock):
        raise ValueError('unsafe activity lock')
    fd = os.open(lock, os.O_RDWR | os.O_CREAT | getattr(os, 'O_NOFOLLOW', 0), 0o600)
    try:
        with _locked(fd):
            yield
    finally:
        os.close(fd)


def read_activity(path):
    return json.loads(path.read_text()) if safe_path(path) and path.is_file() and path.stat().st_size <= 8192 else {}


# The used list holds only names from the registration's watched list, so it is never larger than the registration,
# which ``record`` reads up to this size.
REGISTRATION_BYTES = 1024 * 1024


def read_used(path):
    """The per-turn used file beside the activity file, or ``{}``."""
    try:
        if not safe_path(path) or not path.is_file() or path.stat().st_size > REGISTRATION_BYTES:
            return {}
        value = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def checkpoint_stop(hook, registration, path, value, *, post=checkpoint_post):
    state = value.get('checkpoint', {})
    if (state.get('protocol') != 1 or state.get('turn_id') != hook.get('turn_id')
            or type(hook.get('stop_hook_active')) is not bool):
        return {}
    try:
        # Separate from the frequently replaced observation. Later action hooks
        # must never replace a durable spent receipt with a non-durable file.
        receipt_path = path.with_suffix('.checkpoint.json')
        with activity_lock(path):
            if read_activity(path).get('sequence') != value['sequence']:
                return {}  # A later hook has already continued the session.
            receipt = checkpoint_receipt(receipt_path)
            spent = receipt.get('root_turn_id') == state['root_turn_id']
            allow = not (spent or state.get('spent') or hook['stop_hook_active'])
            state['spent'] = True
            state['checked_at'] = time.time()
            receipt = {'registration_id':registration['registration_id'],
                       'session_id':hook['session_id'], 'root_turn_id':state['root_turn_id'],
                       'turn_id':hook['turn_id'], 'claim_id':receipt.get('claim_id') if spent else str(uuid.uuid4()),
                       'continuation':receipt.get('continuation') if spent else None,
                       'continuation_sha256':receipt.get('continuation_sha256') if spent else None}
            # Spend locally before the shared atomic episode claim; no network
            # wait holds this lock or prevents a later activity observation.
            write_state(receipt_path,receipt,durable=True)
            write_state(path,value)
        binding_fields = {}
        try:
            binding = json.loads(Path(registration['workspace']).joinpath('.qorqut/session-binding.json').read_text())
            if (binding['registration_id'] == registration['registration_id'] and binding['session_id'] == hook['session_id']
                    and type(binding['generation']) is int):
                binding_fields['binding_generation'] = binding['generation']
        except (OSError, ValueError, KeyError):
            pass
        result = post(registration, {
            **binding_fields, 'registration_id':registration['registration_id'], 'session_id':hook['session_id'],
            'turn_id':hook['turn_id'], 'allow_correction':allow, 'claim_id':receipt['claim_id'] if allow else None})
        state['state'] = result.get('state','checked')
        reason = result.get('correction')
        if allow and isinstance(reason,str) and reason.strip() and len(reason) <= 2500:
            registration_path = Path(registration['workspace']) / '.qorqut/registration.json'
            policy = agentic_policy(registration_path)
            reason = policy.completion_wrapper(policy.from_prepared(registration_path), reason)
            state['state'] = 'correction_sent'
            state.pop('ended', None)
            state['continuation']=receipt['continuation']=reason
            with activity_lock(path):
                if read_activity(path).get('sequence') != value['sequence']:
                    return {}  # Do not publish a stale correction or overwrite new activity.
                write_state(receipt_path,receipt,durable=True)
                write_state(path,value)
            return {'decision':'block','reason':reason}
    except (OSError,ValueError,TypeError,KeyError):
        state['state'] = 'unavailable'
    with activity_lock(path):
        if read_activity(path).get('sequence') == value['sequence']:
            write_state(path,value)
    return {}


def checkpoint_receipt(path):
    if not safe_path(path):
        raise ValueError('unsafe checkpoint receipt')
    if not path.exists():
        return {}
    size, open_to_others = private_size(path)
    if open_to_others or size > 4096:
        raise ValueError('invalid checkpoint receipt')
    receipt = json.loads(path.read_text())
    if not isinstance(receipt, dict):
        raise ValueError('invalid checkpoint receipt')
    return receipt


def emit_attention(hook, registration_path, runtime, output, stream, *, deadline=None):
    """Compose a reminder with the complete existing hook response, best effort."""
    def plain():
        stream.write(json.dumps(output, separators=(',', ':')) + '\n')
        stream.flush()
        return True
    if (hook.get('hook_event_name') not in {'PostToolUse', 'PostToolUseFailure'}
            or hook.get('agent_id') or hook.get('parent_session_id')):
        return plain()
    if deadline is None:
        deadline = time.monotonic() + ATTENTION_SECONDS
    try:
        registration = json.loads(registration_path.read_text())
        session = str(uuid.UUID(hook['session_id']))
        if not session_owner(runtime, session):
            return plain()
        base = {'registration_id': registration['registration_id'], 'session_id': session}
        def post(action, claim=None):
            remaining = deadline - time.monotonic() - OUTPUT_RESERVE
            if remaining <= 0:
                raise TimeoutError('attention hook budget exhausted')
            body = {**base, 'action': action}
            if claim is not None:
                body['claim'] = claim
            return checkpoint_post(registration, body, route='/api/agent/attention-hook',
                                   timeout=min(1, remaining))['result']
        claim = post('claim')
        if not isinstance(claim, dict) or not isinstance(claim.get('text'), str):
            return plain()
        occurrence, token = str(uuid.UUID(claim['id'])), str(uuid.UUID(claim['claim_token']))
        combined = dict(output)
        specific = dict(combined.get('hookSpecificOutput') or {})
        if specific.get('hookEventName') not in (None, hook['hook_event_name']):
            return plain()
        specific['hookEventName'] = hook['hook_event_name']
        specific['additionalContext'] = '\n\n'.join(filter(None, [specific.get('additionalContext'), claim['text']]))
        combined['hookSpecificOutput'] = specific
        if post('begin', claim) is not True:
            return plain()
    except Exception:
        # A lost begin response leaves the host's begun claim uncertain, and no
        # attention bytes are emitted. Existing recovery output still survives.
        return plain()
    try:
        try:
            from qorqut.bootstrap.activity_context import emit_claimed_output
        except ImportError:
            from activity_context import emit_claimed_output
        from datetime import datetime, timezone
        receipt = {key: claim[key] for key in ('id', 'claim_token', 'claim_consumer_id',
            'claim_binding_generation', 'focus_generation', 'registration_id')}
        path = Path(registration['workspace']) / '.qorqut' / 'attention-receipts' / (occurrence + '-' + token + '.json')
        emit_claimed_output(combined, stream, path, receipt, begin=lambda: True,
            settle=lambda saved: post('settle', claim), clock=lambda: datetime.now(timezone.utc).isoformat())
        return True
    except Exception:
        # Never print a second response after a partial write or failed flush.
        # The host quarantines a begun emission and later recovers its receipt.
        return False


def continuing_claude_session(previous, registration, session_id, runtime, owner, boot_id, pid_namespace):
    """Trust a changed cwd only for this registration's still-live bound Claude session."""
    return (runtime == 'claude-code' and isinstance(previous, dict)
        and previous.get('agent_id') == registration.get('agent_id')
        and previous.get('registration_id') == registration.get('registration_id')
        and previous.get('session_id') == session_id
        and previous.get('runtime') == runtime
        and previous.get('state') in {'idle', 'running'}
        and isinstance(owner, str) and bool(owner)
        and previous.get('owner') == owner
        and previous.get('boot_id') == boot_id
        and previous.get('pid_namespace') == pid_namespace
        and owner_alive(owner))


# The note tools own every file under a project's own `notes` folder: the folder holds registered `.md` notes
# only, and every other file belongs in the project's `work` folder. A raw write there is refused naming the
# note tool or the work folder to use instead, and a finished shell command is scanned for the files it wrote
# and reported to the service, which raises the flare. A notes root is the fixed folder layout below operations,
# `<projects>/<slug>(/subprojects/<slug>)*/notes` (an archived project's too); a code repository's own `notes`
# folder is not one.
NOTE_EDIT_TOOLS = frozenset({'Write', 'Edit', 'MultiEdit', 'NotebookEdit'})
NOTE_PATH_KEYS = {'Write': 'file_path', 'Edit': 'file_path', 'MultiEdit': 'file_path', 'NotebookEdit': 'notebook_path'}
APPLY_PATCH = 'apply_patch'
PATCH_HEADERS = ('*** Add File: ', '*** Update File: ', '*** Delete File: ', '*** Move to: ')
# Claude's Bash and the shell-exec tools Codex reports; a command's result is scanned when it finishes.
SHELL_TOOLS = frozenset({'Bash', 'shell', 'local_shell', 'exec', 'exec_command', 'unified_exec', 'write_stdin'})
NOTES_SCAN_ENTRIES = 2000  # A scan stops after this many entries, so it stays cheap; health reads cover the rest.
NOTES_PROJECT_ENTRIES = 2000  # Project folders one discovery visits; the instance's own projects are far fewer.
NOTES_SCAN_PENDING = 8  # Shell commands whose start time is kept for their PostToolUse.
NOTES_REPORT_PATHS = 20  # The most paths one report carries, as the service accepts.
NOTES_FLARE_TIMEOUT = 1  # The detached reporter bounds its own network wait.
NOTES_PATH_LIMIT = 4096  # The service's per-path bound.
NOTES_REPORT_BYTES = 100 * 1024  # Keep the detached helper's single argument below OS limits.
# The map of files moved out of the projects' notes folders, and its bound: one hop, never outside operations.
MOVED_FILES = '.runtime/moved-files.json'
MOVED_FILES_BYTES = 512 * 1024


def notes_operations(registration):
    """Prepared agent workspaces are under ``operations/agents``."""
    workspace = Path(registration['workspace'])
    if not workspace.is_absolute() or workspace.parent.name != 'agents':
        raise ValueError('invalid agent workspace')
    return workspace.parent.parent.resolve()


def notes_root_for(target, operations):
    """Match only projects/<slug>(/subprojects/<slug>)*/notes/<file>."""
    try:
        parts = target.relative_to(operations / 'projects').parts
    except ValueError:
        return None
    if len(parts) < 3:
        return None
    index = 1
    while index + 1 < len(parts) and parts[index] == 'subprojects':
        index += 2
    if index + 1 >= len(parts) or parts[index] != 'notes':
        return None
    return operations.joinpath('projects', *parts[:index + 1])


def notes_projects(operations):
    """Discover only project-layout notes roots, without descending into code or following symlinks."""
    roots, pending, checked = [], [operations / 'projects'], 0
    while pending:
        parent = pending.pop()
        try:
            with os.scandir(parent) as entries:
                for entry in entries:
                    try:
                        if not entry.is_dir(follow_symlinks=False):
                            continue
                        checked += 1  # One project folder, so the bound counts projects, not their files.
                        if checked > NOTES_PROJECT_ENTRIES:
                            return roots
                        folder = Path(entry.path)
                        notes = folder / 'notes'
                        if notes.is_dir() and not notes.is_symlink():
                            roots.append(notes)
                        subprojects = folder / 'subprojects'
                        if subprojects.is_dir() and not subprojects.is_symlink():
                            pending.append(subprojects)
                    except OSError:
                        continue
        except OSError:
            continue
    return sorted(roots)


def patch_paths(text):
    """The file paths an apply_patch patch names, as written: absolute, or relative to the session cwd."""
    paths = []
    for line in text.splitlines():
        for header in PATCH_HEADERS:
            if line.startswith(header):
                name = line[len(header):].strip()
                if name:
                    paths.append(name)
    return paths


def notes_writes(hook, operations):
    """The ``(target, notes root)`` pairs this one tool call writes inside one of the notes roots."""
    tool, tool_input = hook.get('tool_name'), hook.get('tool_input')
    if tool in NOTE_EDIT_TOOLS:
        if not isinstance(tool_input, dict):
            return ()
        value = tool_input.get(NOTE_PATH_KEYS[tool])
        if not isinstance(value, str) or not value:
            value = tool_input.get('path')
        names = [value] if isinstance(value, str) and value else []
    elif tool == APPLY_PATCH:
        text = tool_input if isinstance(tool_input, str) else None
        if text is None and isinstance(tool_input, dict):
            for key in ('input', 'patch', 'command'):
                value = tool_input.get(key)
                if isinstance(value, str):
                    text = value
                    break
                if (isinstance(value, list) and len(value) >= 2 and value[0] == APPLY_PATCH
                        and isinstance(value[-1], str)):
                    text = value[-1]  # {"command": ["apply_patch", "*** Begin Patch..."]}
                    break
        names = patch_paths(text) if isinstance(text, str) else []
    else:
        return ()
    cwd = hook.get('cwd')
    base = Path(cwd) if isinstance(cwd, str) and cwd else None
    found = []
    for name in names:
        try:
            target = Path(name)
            if not target.is_absolute():
                if base is None:
                    continue
                target = base / target
            target = Path(os.path.abspath(target))
            physical = target.resolve()
        except (OSError, RuntimeError, ValueError):
            continue
        root = notes_root_for(target, operations)
        if root is None:
            target = physical
            root = notes_root_for(target, operations)
        if root is not None:
            found.append((target, root))
    return found


def notes_denial(writes):
    """The deny decision for a refused raw write, naming the note tool or the work folder instead."""
    lines = []
    for target, root in writes[:5]:
        if target.suffix == '.md':
            guide = ("`notes_create` (with `folder`) for a new note" if not target.exists() else
                     "`notes_update` (edits or append) if it is a registered note, `notes_register` if it is an "
                     "unregistered file")
        else:
            moved = root.parent / 'work' / target.relative_to(root)
            guide = f"the project's `work/` folder holds it, same layout: `{moved}`"
        lines.append(f"`{target}`: {guide}.")
    if len(writes) > 5:
        lines.append(f"and {len(writes) - 5} more files")
    reason = ("Not written. A project's notes folder holds registered `.md` notes only, managed with the note "
              "tools, never Write, Edit, MultiEdit, NotebookEdit or apply_patch; every other file belongs in the "
              "project's `work/` folder. " + ' '.join(lines))
    return {'hookSpecificOutput': {'hookEventName': 'PreToolUse', 'permissionDecision': 'deny',
                                   'permissionDecisionReason': reason}}


def notes_scan(roots, started):
    """The files under the notes roots that are new or changed since a shell command started.

    A file's own change time (mtime, or ctime for one moved in with its times preserved) after the start
    covers both; the walk never follows a symlink and stops at a bounded number of entries."""
    found, checked = [], 0
    for root in roots:
        pending = [root]
        while pending:
            folder = pending.pop()
            try:
                with os.scandir(folder) as entries:
                    for entry in entries:
                        checked += 1
                        if checked > NOTES_SCAN_ENTRIES:
                            return found
                        try:
                            if entry.is_dir(follow_symlinks=False):
                                pending.append(Path(entry.path))
                            elif entry.is_file(follow_symlinks=False) or entry.is_symlink():
                                info = entry.stat(follow_symlinks=False)
                                if max(info.st_mtime, info.st_ctime) > started:
                                    found.append(Path(entry.path))
                        except OSError:
                            continue
            except OSError:
                continue
    return found


def notes_report(found, event='PostToolUse'):
    """The feedback after a shell command, naming the notes it wrote and what to do with each."""
    names = ', '.join(f'`{path}`' for path in found[:NOTES_REPORT_PATHS])
    if len(found) > NOTES_REPORT_PATHS:
        names += f', and {len(found) - NOTES_REPORT_PATHS} more'
    parts = [f"A project's notes folder holds registered `.md` notes only, managed with the note tools, never "
             f"the shell; every other file belongs in the project's `work/` folder. Since this command started, "
             f"these files in one are new or changed: {names}."]
    if any(path.suffix == '.md' for path in found):
        parts.append("Register an existing `.md` with notes_register, edit a registered note with notes_update "
                     "(edits or append), and create one with notes_create (folder for a subfolder).")
    if any(path.suffix != '.md' for path in found):
        parts.append("Move the other files under the project's `work/` folder, same layout.")
    parts.append("Qorqbot reports this for the Learning Applier's review.")
    return {'hookSpecificOutput': {'hookEventName': event, 'additionalContext': ' '.join(parts)}}


def notes_reports(registration, session_id, operations, roots, found):
    """One service report per project: the shell-written files as paths relative to the project workspace."""
    reports = []
    for root in roots:
        candidates = sorted(f'notes/{path.relative_to(root).as_posix()}'
                            for path in found if root in path.parents)
        paths = []
        for value in candidates:
            if len(paths) >= NOTES_REPORT_PATHS:
                break
            if len(value) > NOTES_PATH_LIMIT:
                continue  # The service refuses a path it cannot hold, so it is not sent.
            body = json.dumps([*paths, value], ensure_ascii=False).encode('utf-8', 'surrogateescape')
            if len(body) <= NOTES_REPORT_BYTES:
                paths.append(value)
        if paths:
            reports.append({'registration_id': registration.get('registration_id'), 'session_id': session_id,
                            'action': 'notes-written',
                            'project_folder': root.parent.relative_to(operations).as_posix(), 'paths': paths})
    return reports


def notes_enforcement(hook, registration, previous, value, session_id, tool_id, *, now=None):
    """The enforcement of this event as ``(output, reports)``; ``value`` keeps the commands awaiting a scan.

    ``output`` is the hook's answer, a refusal or the report of shell-written files; ``reports`` are the
    payloads the service turns into flares. Best effort by design: any fault enforces nothing and disturbs
    no recording, exactly as the other gates do."""
    operations = notes_operations(registration)
    scans = previous.get('notes_scan') if isinstance(previous.get('notes_scan'), dict) else {}
    scans = {key: stamp for key, stamp in scans.items()
             if isinstance(key, str) and isinstance(stamp, (int, float)) and not isinstance(stamp, bool)}
    tool = hook.get('tool_name')
    event = hook.get('hook_event_name')
    # The pending scan times are carried on every event, so a shell command's start survives the other
    # tool calls that run beside it.
    if event == 'PreToolUse' and tool in SHELL_TOOLS and isinstance(tool_id, str) and tool_id:
        scans[tool_id] = time.time() if now is None else now
    started = None
    if event in {'PostToolUse', 'PostToolUseFailure'} and tool in SHELL_TOOLS and isinstance(tool_id, str):
        started = scans.pop(tool_id, None)
    value['notes_scan'] = dict(list(scans.items())[-NOTES_SCAN_PENDING:])
    if event == 'PreToolUse' and tool not in SHELL_TOOLS:
        writes = notes_writes(hook, operations)
        return (notes_denial(writes), ()) if writes else (None, ())
    if started is not None:
        roots = notes_projects(operations)
        found = notes_scan(roots, started)
        if not found:
            return None, ()
        return notes_report(found, event), notes_reports(registration, session_id, operations, roots, found)
    return None, ()


def moved_file_redirect(hook, registration, runtime):
    """The deny decision that sends a read of a moved file to where it is now, or ``None``.

    The owner's file moves out of the projects' notes folders are mapped in ``.runtime/moved-files.json``
    (paths relative to the operations root). One hop, never outside the operations root, and a missing or
    invalid map reads as no redirect: a fault enforces nothing."""
    if hook.get('hook_event_name') != 'PreToolUse':
        return None
    tool, tool_input = hook.get('tool_name'), hook.get('tool_input')
    if not isinstance(tool, str) or not isinstance(tool_input, dict):
        return None
    if runtime == 'claude-code':
        if tool != 'Read':
            return None
        value = tool_input.get('file_path')
    else:  # a Codex read the hook sees a path of; its writing tools are the notes gate's business
        if not (tool.lower().startswith(('read', 'view'))):
            return None
        value = tool_input.get('file_path')
        if not isinstance(value, str) or not value:
            value = tool_input.get('path')
    if not isinstance(value, str) or not value:
        return None
    try:
        operations = notes_operations(registration)
        target = Path(value)
        if not target.is_absolute():
            base = Path(hook.get('cwd')) if isinstance(hook.get('cwd'), str) and hook.get('cwd') else None
            if base is None:
                return None
            target = base / target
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
        with path.open('rb') as stream:
            raw = stream.read(MOVED_FILES_BYTES + 1)
        if len(raw) > MOVED_FILES_BYTES:
            return None
        document = json.loads(raw)
    except (OSError, ValueError):
        return None
    moves = (document.get('moves') if isinstance(document, dict)
             and type(document.get('schema_version')) is int and document['schema_version'] == 1 else None)
    def relative_path(value):
        return (isinstance(value, str) and bool(value) and '\\' not in value and not Path(value).is_absolute()
                and all(part not in ('', '.', '..') for part in value.split('/')))
    if (not isinstance(moves, list) or any(not isinstance(move, dict) or not relative_path(move.get('from'))
                                           or not relative_path(move.get('to')) for move in moves)):
        return None
    for move in moves:
        if move['from'] != relative:
            continue
        to = move['to']
        try:
            moved = (operations / to).resolve()
        except (OSError, RuntimeError, ValueError):
            return None
        if operations not in moved.parents:
            return None
        return {'hookSpecificOutput': {'hookEventName': 'PreToolUse', 'permissionDecision': 'deny',
                                       'permissionDecisionReason': f"This file moved to {moved}; read it there."}}
    return None


def notes_flare(registration_path, runtime, reports):
    """Start detached reporters; the native hook never waits on service requests or inherits their output pipes."""
    for report in reports:
        try:
            import subprocess

            from qorqut_system import processes
            processes.start_in_background([sys.executable, '-I', str(Path(__file__).resolve()), '--registration',
                                           str(registration_path), '--runtime', runtime, '--notes-flare',
                                           json.dumps(report, ensure_ascii=False)],
                                          outlive_caller=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                          stderr=subprocess.DEVNULL, close_fds=True)
        except Exception:
            pass


def notes_flare_main(registration_path, payload, *, post=checkpoint_post):
    """Post once in the detached helper; any service or credential failure ends only the helper."""
    try:
        if not safe_path(registration_path) or registration_path.stat().st_size > REGISTRATION_BYTES:
            return
        registration = json.loads(registration_path.read_text())
        if registration_path != Path(registration['workspace']) / '.qorqut/registration.json':
            return
        report = json.loads(payload)
        post(registration, report, route='/api/agent/attention-hook', timeout=NOTES_FLARE_TIMEOUT)
    except Exception:
        pass


def record(hook, registration_path, runtime, *, now=None):
    now=time.time() if now is None else now
    event=hook.get('hook_event_name')
    if event not in PHASES: return {}
    session_id=str(uuid.UUID(hook['session_id']))
    if not safe_path(registration_path) or registration_path.stat().st_size>REGISTRATION_BYTES:
        raise ValueError('invalid registration')
    registration=json.loads(registration_path.read_text())
    workspace=Path(registration['workspace'])
    if (not workspace.is_absolute() or registration_path!=workspace/'.qorqut/registration.json'):
        raise ValueError('workspace mismatch')
    cwd_matches = Path(hook.get('cwd','')).resolve() == workspace.resolve()
    directory=workspace/'.qorqut/activity'
    if not safe_path(directory): raise ValueError('unsafe directory')
    private_folder(directory)
    path=directory/(session_id+'.json')
    with activity_lock(path):
        previous=read_activity(path)
        owner=session_owner(runtime,session_id)
        if sys.platform == 'darwin':
            from qorqut import process_info
            boot_id=process_info.boot_id();pid_namespace=process_info.namespace_id()
        elif FOLDER_FLAGS:
            boot_id=(PROC_ROOT/'sys/kernel/random/boot_id').read_text().strip()
            pid_namespace=str((PROC_ROOT/'self/ns/pid').readlink())
        else:
            from qorqut_system import processes
            boot_id=processes.boot_id();pid_namespace=processes.namespace_id()
        if not cwd_matches and not continuing_claude_session(
                previous, registration, session_id, runtime, owner, boot_id, pid_namespace):
            raise ValueError('workspace mismatch')
        state=PHASES[event] if owner else 'unknown'
        if event=='SessionEnd': state='offline'
        value={'agent_id':registration['agent_id'],'registration_id':registration['registration_id'],
            'session_id':session_id,'runtime':runtime,'state':state,'owner':owner,
            'boot_id':boot_id,'pid_namespace':pid_namespace,
            'activity_at':now,'sequence':max(time.time_ns(),previous.get('sequence',0)+1),'reminder_at':previous.get('reminder_at',now)}
        genuine = previous.get('genuine_tool_activity')
        if not isinstance(genuine, dict):
            genuine = None
        tool_id = hook.get('tool_use_id')
        if (owner and event in {'PostToolUse', 'PostToolUseFailure'} and not hook.get('agent_id')
                and not hook.get('parent_session_id') and isinstance(tool_id, str) and 0 < len(tool_id) <= 120):
            if not genuine or genuine.get('tool_id') != tool_id:
                genuine = {'tool_id': tool_id, 'at': now}
        if isinstance(genuine, dict):
            value['genuine_tool_activity'] = genuine
        protocols = registration.get('checkpoint_protocol')
        checkpoint_enabled = isinstance(protocols, dict) and protocols.get(runtime) in (1,2)  # 2 is recorded by older preparations; it now behaves as 1
        if checkpoint_enabled:
            previous_checkpoint = previous.get('checkpoint', {})
            receipt = checkpoint_receipt(path.with_suffix('.checkpoint.json'))
            if receipt.get('root_turn_id') == previous_checkpoint.get('root_turn_id') and receipt:
                previous_checkpoint = {**previous_checkpoint, 'spent':True,
                                       'continuation':receipt.get('continuation'),
                                       'continuation_sha256':receipt.get('continuation_sha256')}
            reads = registration.get('read_operations')
            value['checkpoint'] = checkpoint_activity(hook, previous_checkpoint, runtime=runtime,
                reads=frozenset(reads) if isinstance(reads, list) else frozenset())
            watched = registration.get('extension_watched_tools')
            watched = frozenset(name for name in watched if isinstance(name, str)) if isinstance(watched, list) else frozenset()
            owner_turn = registration.get('extension_owner_turn') is True
            if watched or owner_turn:
                turn_path = path.with_suffix('.used.json')
                turn = turn_activity(hook, value['checkpoint'], read_used(turn_path), runtime=runtime,
                                     watched=watched, owner_turn=owner_turn, before=previous_checkpoint)
                if turn is not None:
                    write_state(turn_path, turn)
        output={}
        reports=()
        feedback=directory/(session_id+'.feedback.json')
        work_at=None
        if safe_path(feedback) and feedback.is_file() and feedback.stat().st_size<4096:
            work_at=json.loads(feedback.read_text()).get('work_updated_at')
        # The note tools own every file under a project's notes folder: a raw write is refused naming the
        # note tool or the work folder to use instead, and a finished shell command is scanned for the files
        # it wrote. A read of a file the owner moved away is sent to where it is now. Best effort, exactly as
        # the other gates are: a fault enforces nothing.
        try:
            notes_tool_id = tool_id or hook.get('tool_call_id') or hook.get('call_id')
            output,reports=notes_enforcement(hook,registration,previous,value,session_id,notes_tool_id,now=now)
        except Exception:
            output,reports={},()
        if not output:
            try:
                output=moved_file_redirect(hook,registration,runtime) or {}
            except Exception:
                output={}
        # Completion checks own this reminder. Preserve the old throttled soft
        # hint only for runtimes whose checkpoint protocol is off.
        policy = agentic_policy(registration_path)
        if not output and policy.activity_reminder_due(checkpoint_enabled=checkpoint_enabled, event=event, state=state,
                now=now, reminder_at=value['reminder_at'], work_at=work_at):
            value['reminder_at']=now
            output={'hookSpecificOutput':{'hookEventName':event,'additionalContext':policy.from_prepared(registration_path).render('activity-reminder')}}
        write_state(path,value)
    if reports:
        notes_flare(registration_path,runtime,reports)
    if checkpoint_enabled and owner and event == 'Stop':
        native = hook if runtime == 'codex' else {**hook, 'turn_id':value['checkpoint'].get('turn_id')}
        output = checkpoint_stop(native, registration, path, value)
    return output


CONNECTOR_PREFIX = 'mcp__claude_ai_'
CONNECTOR_READS = frozenset('get list search read find fetch query lookup view describe check count'.split())
CONNECTOR_CHANGES = frozenset(('create send update delete remove write reply forward add set edit modify move archive '
    'cancel invite share upload publish insert apply approve reject run execute').split())
CONNECTOR_UNCHECKED = "Qorqbot couldn't confirm the owner's approval, so this connector action was blocked. Try again in a moment."


def connector_is_read(tool_name):
    """Only a name that plainly reads passes without approval, so a new or unusual tool is gated by default."""
    name = re.sub(r'(?<=[a-z0-9])(?=[A-Z])', '_', tool_name.rsplit('__', 1)[-1]).lower()
    words = [word for word in re.split(r'[^a-z0-9]+', name) if word]
    return bool(words) and words[0] in CONNECTOR_READS and not CONNECTOR_CHANGES.intersection(words)


def connector_denial(reason):
    return {'hookSpecificOutput': {'hookEventName': 'PreToolUse', 'permissionDecision': 'deny',
                                   'permissionDecisionReason': reason}}


def connector_gate(hook, registration_path, post=checkpoint_post):
    """None lets the call continue; anything uncertain refuses it. Must answer before the hook's own timeout, which would allow it."""
    tool = hook.get('tool_name')
    if not isinstance(tool, str) or not tool.startswith(CONNECTOR_PREFIX) or connector_is_read(tool):
        return None
    try:
        registration = json.loads(Path(registration_path).read_text())
        result = post(registration, {'registration_id': registration['registration_id'], 'session_id': hook['session_id'],
                                     'tool_name': tool, 'tool_input': hook['tool_input']},
                      route='/api/agent/connector-gate', timeout=CONNECTOR_TIMEOUT)
    except Exception:
        return connector_denial(CONNECTOR_UNCHECKED)
    if result.get('decision') == 'allow':
        return None
    reason = result.get('reason')
    return connector_denial(reason if isinstance(reason, str) and reason else CONNECTOR_UNCHECKED)


def connector_main(registration_path):
    try:
        output = connector_gate(json.loads(sys.stdin.read(4 * 1024 * 1024)), registration_path)
    except Exception:
        output = connector_denial(CONNECTOR_UNCHECKED)
    if output:
        sys.stdout.write(json.dumps(output, separators=(',', ':')) + '\n')


SKILL_GATE_PREFIX = 'mcp__qorqut__'
SKILL_GATE_ROUNDS = 3  # Refusal rounds per skill per conversation; after the last one the calls go through.
SKILL_GATE_ROUND_SECONDS = 10  # Refusals within this time of a round's first refusal are that round (a parallel batch).
SKILL_GATE_RECORD_BYTES = 64 * 1024


def skill_gate_record_path(workspace, session_id):
    import hashlib
    return Path(workspace) / '.qorqut/skill-reads' / (hashlib.sha256(session_id.encode()).hexdigest() + '.json')


def skill_gate_setup(hook, registration_path):
    """The prepared registration, the prepared instruction helper and this conversation's record path."""
    session = hook.get('session_id')
    if not isinstance(session, str) or not 0 < len(session) <= 200:
        raise ValueError('session')
    registration_path = Path(registration_path)
    if not safe_path(registration_path) or registration_path.stat().st_size > 1024 * 1024:
        raise ValueError('registration')
    registration = json.loads(registration_path.read_text())
    workspace = Path(registration['workspace'])
    if not workspace.is_absolute() or registration_path != workspace / '.qorqut/registration.json':
        raise ValueError('workspace mismatch')
    return registration, workspace, skill_gate_record_path(workspace, session)


def skill_gate_load(path):
    if not safe_path(path) or not path.exists():
        return {}
    if path.stat().st_size > SKILL_GATE_RECORD_BYTES:
        raise ValueError('record')
    value = json.loads(path.read_text())
    if not isinstance(value, dict):
        raise ValueError('record')
    return value


def skill_gate_save(path, value):
    data = json.dumps(value, separators=(',', ':'))
    if len(data) <= SKILL_GATE_RECORD_BYTES:
        write_state(path, value)


@contextmanager
def skill_gate_record(path):
    directory = path.parent
    if not safe_path(directory):
        raise ValueError('unsafe directory')
    private_folder(directory)
    with activity_lock(path):
        yield skill_gate_load(path)


def skill_gate_read(hook, registration_path):
    """A successful Skill call records that skill as read in this conversation; `plugin:name` counts as `name`."""
    response = hook.get('tool_response')
    if hook.get('tool_name') != 'Skill' or isinstance(response, dict) and response.get('success') is False:
        return
    tool_input = hook.get('tool_input')
    name = tool_input.get('skill') if isinstance(tool_input, dict) else None
    if not isinstance(name, str):
        return
    name = name.strip().lstrip('/').rsplit(':', 1)[-1]
    if not name or len(name) > 200:
        return
    _, _, path = skill_gate_setup(hook, registration_path)
    with skill_gate_record(path) as record:
        read = record.get('read') if isinstance(record.get('read'), list) else []
        if name not in read:
            record['read'] = [*read, name][-200:]
            skill_gate_save(path, record)


def skill_gate_operations(operation, tool_input):
    """The Qorqut calls one tool call makes: itself, or for a batch the calls inside it."""
    if operation != 'operations_batch':
        return [operation]
    entries = tool_input.get('operations') if isinstance(tool_input, dict) else None
    if not isinstance(entries, list):
        return []
    return list(dict.fromkeys(entry['operation'] for entry in entries[:100]
                              if isinstance(entry, dict) and isinstance(entry.get('operation'), str)))


def skill_gate(hook, registration_path, *, now=None):
    """None lets the call continue. A refusal only for a Qorqut tool that an unread listed skill covers."""
    tool = hook.get('tool_name')
    if hook.get('hook_event_name') != 'PreToolUse' or not isinstance(tool, str) or not tool.startswith(SKILL_GATE_PREFIX):
        return None
    operation = tool[len(SKILL_GATE_PREFIX):]
    if not operation:
        return None
    registration, workspace, path = skill_gate_setup(hook, registration_path)
    policy = agentic_policy(registration_path)
    # Only the prepared policy can exempt a lookup from every skill pattern. Batches still check their inner calls.
    ungated = getattr(policy, 'SKILL_GATE_UNGATED', None)
    if (operation != 'operations_batch' and isinstance(hook.get('tool_input'), dict)
            and isinstance(ungated, frozenset) and operation in ungated):
        return None
    # Every installed skill that is not loaded in full counts. The first-conversation skills always count as loaded for
    # the configured Ordubashy: whether this start carried them is not known here, and a wrong refusal costs more than a
    # missed one.
    loaded = (*policy.ALWAYS_SKILLS, *policy.FIRST_CONVERSATION_SKILLS) if registration.get('operational_intake_enabled') is True else ()
    listed = policy.skill_gate_map(workspace, 'claude-code', loaded)
    checks = []
    for name in skill_gate_operations(operation, hook.get('tool_input')):
        covering = sorted({skill for pattern, skill in listed if policy.skill_gate_covers(pattern, name)})
        if covering:
            checks.append((name, covering))
    if not checks:
        return None
    now = time.time() if now is None else now
    refused = None
    with skill_gate_record(path) as record:
        before = json.dumps(record, sort_keys=True)
        read = record.get('read') if isinstance(record.get('read'), list) else []
        rounds = record.get('refusals') if isinstance(record.get('refusals'), dict) else {}
        for name, covering in checks:
            blocking = []
            for skill in covering:
                if skill in read:
                    continue
                entry = rounds.get(skill) if isinstance(rounds.get(skill), dict) else {}
                count, started = entry.get('rounds', 0), entry.get('round_at')
                if not isinstance(count, int) or not isinstance(started, (int, float, type(None))):
                    count, started = SKILL_GATE_ROUNDS, None  # A record this code did not write: let the call through.
                if entry.get('released_at') is not None:
                    entry['passed'] = entry.get('passed', 0) + 1 if isinstance(entry.get('passed'), int) else 1
                elif started is not None and 0 <= now - started < SKILL_GATE_ROUND_SECONDS:
                    blocking.append(skill)  # The same round, for example a parallel batch.
                elif count >= SKILL_GATE_ROUNDS:
                    entry.update({'released_at': now, 'passed': 1})  # The safety valve: counted, then let through.
                else:
                    entry.update({'rounds': count + 1, 'round_at': now})
                    blocking.append(skill)
                rounds[skill] = entry
            if blocking:
                refused = (name, blocking)  # A batch is refused at its first covered call with an unread skill.
                break
        if rounds:
            record['refusals'] = rounds
        if json.dumps(record, sort_keys=True) != before:
            skill_gate_save(path, record)
    if not refused:
        return None
    return connector_denial(policy.skill_gate_refusal(skill_gate_messages(policy, registration_path), *refused))


def skill_gate_messages(policy, registration_path):
    try:
        return policy.from_prepared(registration_path)
    except Exception:
        return None  # The built-in wording is used.


def skill_gate_main(registration_path):
    """Fail open: any fault lets the call continue and records nothing."""
    try:
        raw = sys.stdin.read(4 * 1024 * 1024 + 1)
        if len(raw) > 4 * 1024 * 1024:
            return
        hook = json.loads(raw)
        if not isinstance(hook, dict):
            return
        if hook.get('hook_event_name') == 'PostToolUse':
            skill_gate_read(hook, registration_path)
            return
        output = skill_gate(hook, registration_path)
        if output:
            sys.stdout.write(json.dumps(output, separators=(',', ':')) + '\n')
    except Exception:
        pass


def handoff_closes(hook):
    """Whether this call filed the handoff its conversation is closed for (``domains/compaction_handoff.py``), called alone or
    in a batch. A refused filing, and one nobody asked for, closes nothing."""
    tool, blocks = hook.get('tool_name'), hook.get('tool_response')
    if (hook.get('hook_event_name') != 'PostToolUse' or not isinstance(tool, str)
            or HANDOFF not in skill_gate_operations(operation_name(tool), hook.get('tool_input'))):
        return False
    for block in blocks if isinstance(blocks, list) else ():
        try:
            data = json.loads(block['text'])['data']
            rows = data['results'] if operation_name(tool) != HANDOFF else [{'operation': HANDOFF, 'result': {'data': data}}]
            if any(row['operation'] == HANDOFF and (row.get('result', {}).get('data') or {}).get('closes_conversation') is True
                   for row in rows):
                return True
        except (KeyError, TypeError, ValueError, AttributeError):
            continue
    return False


def main():
    deadline = time.monotonic() + ATTENTION_SECONDS
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--registration',type=Path,required=True)
    parser.add_argument('--runtime',choices=('claude-code','codex'),required=True)
    parser.add_argument('--connector-gate',action='store_true')
    parser.add_argument('--skill-gate',action='store_true')
    parser.add_argument('--notes-flare')
    args=parser.parse_args()
    if args.notes_flare:
        notes_flare_main(args.registration, args.notes_flare)
        return
    if args.connector_gate:
        connector_main(args.registration)
        return
    if args.skill_gate:
        skill_gate_main(args.registration)
        return
    output={}
    hook={}
    try:
        raw=sys.stdin.read(4 * 1024 * 1024 + 1)
        if len(raw)>4 * 1024 * 1024: raise ValueError('oversized hook')
        hook=json.loads(raw)
        output=record(hook,args.registration,args.runtime)
        specific=output.get('hookSpecificOutput') if isinstance(output,dict) else None
        if isinstance(specific,dict) and specific.get('permissionDecision')=='deny':
            # A refusal outranks a pending background delivery, which stays for the next event.
            emit_attention(hook,args.registration,args.runtime,output,sys.stdout,deadline=deadline)
            return
        if args.runtime=='claude-code' and handoff_closes(hook):
            # The turn ends here, without another request (Codex would go on). A pending reminder or background delivery
            # is not spent on a conversation that is over: it stays for the next one.
            sys.stdout.write(json.dumps({'continue':False,'stopReason':'Handoff filed'},separators=(',',':'))+'\n')
            return
        if os.environ.get('QORQUT_INSTALLATION_CONFIG'):  # Without it ``emit`` has nothing to deliver.
            try:
                from qorqut.bootstrap.activity_context import emit
            except ImportError:
                pass  # Historical standalone installs still record activity.
            else:
                if emit(hook, args.registration, args.runtime, output, sys.stdout,
                        deliver=lambda value, stream: emit_attention(hook, args.registration, args.runtime, value, stream,
                                                                     deadline=deadline)):
                    return
    except (OSError,ValueError,KeyError,TypeError,AttributeError):
        pass  # Hook bookkeeping is best-effort for the user's work.
    emit_attention(hook, args.registration, args.runtime, output, sys.stdout, deadline=deadline)


if __name__=='__main__':
    main()
