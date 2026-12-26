"""One-time move of an installation's agents from tmux terminals to managed sessions.

Until this release every agent ran as an interactive Claude Code or Codex client inside a tmux session of the installation's
own tmux server. From now on every agent is a managed session (a detached host process drives a headless client) and there is
no tmux. This tool carries an installation over, with the service stopped::

    python -m qorqut.migration.managed_cutover inspect --instance-root ROOT [--json]
    python -m qorqut.migration.managed_cutover apply   --instance-root ROOT [--only AGENT_ID] [--force] [--json]

``inspect`` changes nothing. It reports, per agent, whether a tmux session exists, which client really runs in it (decided from the
process, never from the profile), its pid, the conversation it holds (from the database and from the process), model, effort,
whether a turn is running, and what ``apply`` would do. The owner's own shell sessions in the same tmux server are listed and
never touched.

``apply`` refuses on an installation whose setting (``managed_runtime/mode.py``) says ``terminal``: the owner chose terminals in
Settings, and Settings is the way back. It takes the instance lifetime lock (so it refuses while the service runs) and then, agent by agent, stopping at the
first failure: records the client, model and effort the client was started with in the agent's ``options.json``; ends the
client with SIGTERM (waits for a turn in progress up to ``--wait-seconds`` unless ``--force``), verifies by pid and start time
that it is gone; ends the helpers the client leaves behind (an MCP bridge, a tool: its children, and any process still in the agent's
terminal session whose parent has ended, each by pid and start time, never by name); ends the agent's tmux session; removes the per-agent leftovers that only served terminals. Database rows are
never edited: they stay as history and the service settles them on its next start; the next input resumes the recorded
conversation. A second run only finishes what is left. The tool is not all-or-nothing: when one agent is refused (a running turn, ``--wait-seconds``
too short), the agents handled before it are already ended and stay ended, and the output says so.

Codex's app-server daemon (``codex app-server --managed-daemon`` and its ``pid-update-loop``) is started detached by the interactive
Codex client and shared by every Codex window of the same Codex home, possibly including Codex used outside Qorqbot. It is reported
by ``inspect`` and in the apply record, never ended.

Why SIGTERM (measured with the real clients, see the package report): Claude Code and Codex both end promptly on it, Claude Code
runs its SessionEnd hook, the conversation file is complete and parseable afterwards and ``claude -p --resume`` /
``codex app-server thread/resume`` continue the same conversation, also when a turn was cut off (the resumed client sees the
unfinished tool call as interrupted). Typing ``/exit`` gives the same result but needs a verified empty composer, which cannot be
proved from outside, so nothing is ever typed into a pane. SIGKILL gives the same conversation but leaves the client's tool
children running and a stale session file, so it is used only after SIGTERM failed and only with ``--force``.

Only the installation's own tmux server is ever addressed (socket name from ``QORQUT_TMUX_SOCKET``, default ``qorqut``, plus the
pre-rename ``bazarlyk`` socket when the variable is unset; folder from ``TMUX_TMPDIR`` or, for a folder installation, ``<root>/.run``),
through ``tmux -L``, and only exact sessions named for a registered agent are ended.
"""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
from itertools import islice
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import time

from qorqut.managed_runtime import mode as runtime_mode
from qorqut.composition.locations import agent_workspace_of
from qorqut.service.instance_arguments import instance_paths_from_arguments
from qorqut.service.ownership import InstanceOwnership
from qorqut_operations.contracts import DomainError
from qorqut_system import platform as _platform
from qorqut_system import private_files as _private_files
from qorqut_system import processes as _processes
from qorqut_system.errors import UnsupportedSystem
from ._commands import command_parser

SHELLS = {'bash', 'zsh', 'sh', 'dash', 'fish'}
CLIENTS = {'claude-code': 'claude', 'codex': 'codex'}      # profile and binding runtime: client
SOCKET_NAME = re.compile(r'[A-Za-z0-9_-]{1,64}')
UUID = re.compile(r'[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}')
MODE_FILE = 'mode.json'
OPTION_KEYS = ('client', 'model', 'effort')
# Client options whose value is the next argument; every other option is a plain switch.
CLAUDE_VALUE_FLAGS = frozenset(
    '--model --effort --settings --permission-mode --session-id --append-system-prompt --system-prompt --mcp-config --add-dir '
    '--allowedTools --allowed-tools --disallowedTools --disallowed-tools --agents --plugin-dir --fallback-model --betas --name -n '
    '--output-format --input-format'.split())
CODEX_VALUE_FLAGS = frozenset(
    '-m --model -c --config -C --cd -s --sandbox -a --ask-for-approval -p --profile -i --image --enable --disable --add-dir '
    '--local-provider --oss-provider'.split())
TERMINAL_CHOSEN = 'This installation runs agents in terminals by the owner\'s choice. Switch to Managed sessions in Settings instead.'
SHARED_SENTENCE = ('This is Codex\'s shared background server for one Codex home, started by the interactive Codex client; other Codex '
                   'windows, possibly ones you use outside Qorqbot, may be using it, so this tool does not end it, and it can be left running.')


class CutoverError(Exception):
    """``message`` is shown to the owner as it is."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code, self.message = code, message


class Machine:
    """The only way to processes, so that a subclass can stand in for the machine."""

    def pids(self):
        return _processes.pids()

    def parent(self, pid):
        return _processes.parent_pid(pid)

    def argv(self, pid):
        return _processes.cmdline(pid)

    def comm(self, pid):
        return _processes.name(pid)

    def exe(self, pid):
        return _processes.exe(pid).name

    def cwd(self, pid):
        return str(_processes.cwd(pid))

    def environ(self, pid):
        return _processes.environ(pid)

    def start(self, pid):
        return _processes.start_token(pid)

    def zombie(self, pid):
        return _processes.is_zombie(pid)

    def session(self, pid):
        return _processes.session_id(int(pid))

    def owner(self, pid):
        return _processes.uids(pid)[0]

    def open_files(self, pid):
        if _platform.family() == 'mac':
            import psutil
            return [item.path for item in psutil.Process(int(pid)).open_files()]
        return _processes.open_links(pid)

    def terminate(self, pid):
        _processes.terminate_pid(int(pid))

    def kill(self, pid):
        _processes.kill_pid(int(pid))

    def alive(self, pid, start):
        """False for a reused pid: its start token differs."""
        try:
            return not self.zombie(pid) and self.start(pid) == start
        except OSError:
            return False

    def sleep(self, seconds):
        time.sleep(seconds)

    def now(self):
        return time.monotonic()


def _try(function, *args, default=None):
    try:
        return function(*args)
    except (OSError, ValueError, KeyError, IndexError, UnsupportedSystem):
        return default


def own_sockets(env):
    configured = (env.get('QORQUT_TMUX_SOCKET') or '').strip()
    if not configured:
        return ['qorqut', 'bazarlyk']         # the second is the name before the rename
    if not SOCKET_NAME.fullmatch(configured):
        raise CutoverError('invalid_configuration', 'QORQUT_TMUX_SOCKET is not a plain socket name')
    return [configured]


def tmux_folder(instance_root, env, explicit=None):
    """The TMUX_TMPDIR of the installation's server, or None for tmux's own default."""
    if explicit or env.get('TMUX_TMPDIR'):
        return str(explicit or env['TMUX_TMPDIR'])
    root = Path(instance_root)
    run = root.parent / '.run'
    return str(run) if root.name == 'instance' and (run / f'tmux-{_processes.user_id()}').is_dir() else None


def _run_tmux(argv, env):
    try:
        done = subprocess.run(argv, env=env, capture_output=True, text=True, timeout=20, stdin=subprocess.DEVNULL)
    except FileNotFoundError:
        return 127, '', 'tmux is not installed'
    except subprocess.TimeoutExpired:
        return 124, '', 'tmux did not answer'
    return done.returncode, done.stdout, done.stderr


def _mentions(err, *texts):
    return any(text in (err or '').lower() for text in texts)


class Tmux:
    """One server of the installation; every command goes through ``-L socket``. ``missing``: tmux is not installed."""

    def __init__(self, socket, folder=None, *, runner=None, executable=None, env=None):
        if not SOCKET_NAME.fullmatch(str(socket)):
            raise CutoverError('foreign_tmux_server', 'Not a plain tmux socket name')
        self.socket, self.missing = socket, False
        self.env = dict(os.environ if env is None else env)
        self.env.pop('TMUX', None)
        self.env.pop('TMUX_PANE', None)
        if folder:
            self.env['TMUX_TMPDIR'] = str(folder)
        self.executable = executable or shutil.which('tmux', path=self.env.get('PATH')) or 'tmux'
        self._runner = runner or _run_tmux

    def run(self, *args):
        if args[:1] in (('-S',), ('-L',)):
            raise CutoverError('foreign_tmux_server', 'A tmux command may not choose its own server')
        return self._runner([self.executable, '-L', self.socket, *args], self.env)

    def sessions(self):
        """``[{id, name}]``, or None when no server runs on this socket."""
        code, out, err = self.run('list-sessions', '-F', '#{session_id}\t#{session_name}')
        if code == 127:
            self.missing = True
            return None
        if code != 0:
            if _mentions(err, 'no server running', 'no such file or directory', 'error connecting'):
                return None
            raise CutoverError('tmux_unreadable', 'tmux did not list its sessions: ' + (err or '').strip()[:200])
        rows = (line.partition('\t') for line in out.splitlines())
        return [{'id': ident, 'name': name} for ident, _, name in rows if ident.startswith('$') and name]

    def pane_pids(self, session_id):
        code, out, err = self.run('list-panes', '-s', '-t', session_id, '-F', '#{pane_pid}')
        if code != 0:
            raise CutoverError('tmux_unreadable', 'tmux did not list the panes of a session: ' + (err or '').strip()[:200])
        return [int(item) for item in out.split() if item.isdigit()]

    def kill_session(self, session_id):
        code, _, err = self.run('kill-session', '-t', session_id)
        if code != 0 and not _mentions(err, 'no server running', "can't find session"):
            raise CutoverError('tmux_kill_failed', 'tmux did not end the session: ' + (err or '').strip()[:200])


def _json_object(text):
    try:
        value = json.loads(text)
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def read_agents(paths):
    """The registered agents with the database's part of their view. An old store may lack native_session_owners."""
    database = Path(paths.database).resolve(strict=True)
    with closing(sqlite3.connect(database.as_uri() + '?mode=ro', uri=True, timeout=30)) as connection:
        connection.execute('PRAGMA query_only=ON')
        rows = connection.execute(
            'SELECT agent_id, name, status, profile_json FROM agent_profiles ORDER BY name, agent_id').fetchall()
        try:
            owners = {agent_id: rest for agent_id, *rest in connection.execute(
                'SELECT agent_id, consumer_id, binding_json, desired_state FROM native_session_owners')}
        except sqlite3.Error:
            owners = {}
    agents = []
    for agent_id, name, status, profile in rows:
        conversation, binding, desired = owners.get(agent_id, (None, None, None))
        runtime = _json_object(profile).get('runtime')
        agents.append({
            'agent_id': agent_id, 'name': name, 'status': status, 'scope': 'global',
            'profile_runtime': runtime if isinstance(runtime, str) else None,
            'session': 'global___' + re.sub('[.:]', '_', agent_id),       # tmux itself replaces . and :
            'workspace': str(agent_workspace_of(paths, agent_id)), 'conversation_db': conversation,
            'db_client': CLIENTS.get(_json_object(binding).get('runtime')), 'desired_state': desired})
    return agents


def option_values(argv, value_flags):
    """``({option: [values]}, positionals)`` of an argument vector without its program."""
    options, positionals, rest = {}, [], iter(argv)
    for item in rest:
        name, assigned, value = item.partition('=')
        if item == '--':
            positionals.extend(rest)
        elif assigned and item.startswith('--'):
            options.setdefault(name, []).append(value)
        elif item.startswith('-'):
            options.setdefault(item, []).extend(islice(rest, 1) if item in value_flags else ())
        else:
            positionals.append(item)
    return options, positionals


def claude_options(argv):
    options, positionals = option_values(argv, CLAUDE_VALUE_FLAGS)
    resumes = [(options[flag] or positionals or [''])[0] for flag in ('--resume', '-r') if flag in options]
    resumes += [item.partition('=')[2] for item in argv if item.startswith('--resume=')]
    return {'model': (options.get('--model') or [None])[-1], 'effort': (options.get('--effort') or [None])[-1],
            'resume': ([None] + list(filter(UUID.fullmatch, resumes)))[-1],
            'headless': '-p' in options or '--print' in options, 'continue': '-c' in options or '--continue' in options}


def codex_options(argv):
    options, positionals = option_values(argv, CODEX_VALUE_FLAGS)
    model, effort = (options.get('--model') or options.get('-m') or [None])[-1], None
    for setting in options.get('-c', []) + options.get('--config', []):
        key, _, value = setting.partition('=')
        value = value.strip().strip('"\'') or None
        if key.strip() == 'model' and model is None:
            model = value
        elif key.strip() == 'model_reasoning_effort':
            effort = value
    subcommand = positionals[0] if positionals else None
    interactive = subcommand in ('resume', 'fork')
    return {'model': model, 'effort': effort, 'subcommand': subcommand,
            'resume': next(filter(UUID.fullmatch, positionals[1:]), None) if interactive else None,
            'headless': subcommand is not None and not interactive}


def classify(machine, pid):
    """``kind`` is shell, claude, codex, headless (a claude or codex run without a terminal), other or gone; ``program`` is the
    argument vector without the executable or the ``node script`` in front of it."""
    argv = _try(machine.argv, pid)
    if not argv:
        return {'kind': 'gone', 'pid': pid}
    comm = _try(machine.comm, pid) or ''
    names, program = {comm, _try(machine.exe, pid) or '', Path(argv[0]).name}, argv[1:]
    if names & {'node', 'nodejs', 'bun'} and program and not program[0].startswith('-'):
        script = Path(program[0]).name
        for client, scripts, package in (('codex', ('codex', 'codex.js'), '/@openai/codex/'),
                                         ('claude', ('claude',), '/@anthropic-ai/claude-code/')):
            if script in scripts or package in program[0]:
                names, program = {client}, argv[2:]
                break
    if names & SHELLS:
        kind = 'shell'
    elif names & {'claude', 'claude.exe'}:
        kind = 'headless' if claude_options(program)['headless'] else 'claude'
    elif 'codex' in names:
        kind = 'headless' if codex_options(program)['headless'] else 'codex'
    else:
        kind = 'other'
    return {'kind': kind, 'pid': pid, 'argv': argv, 'program': program, 'comm': comm}


def children_map(machine):
    children = {}
    for pid in _try(machine.pids, default=[]):
        parent = _try(machine.parent, pid)
        if parent is not None:
            children.setdefault(parent, []).append(pid)
    return children


def _subtree(pid, children):
    found, waiting = [], [pid]
    while waiting:
        found.append(waiting.pop())
        waiting += children.get(found[-1], [])
    return found


class Pane:
    """The processes of one agent's tmux session, sorted by kind; what runs below a client is only in its ``members``."""

    def __init__(self, machine, pane_pids, children=None):
        children = children_map(machine) if children is None else children
        self.machine, self.pane_pids = machine, list(pane_pids)
        self.shells, self.clients, self.others, self.headless = [], [], [], []
        groups = {'shell': self.shells, 'claude': self.clients, 'codex': self.clients, 'headless': self.headless}
        seen, waiting = set(), self.pane_pids[::-1]
        while waiting:
            pid = waiting.pop()
            if pid in seen:
                continue
            seen.add(pid)
            info = classify(machine, pid)
            if info['kind'] == 'gone':
                continue
            info['start'] = _try(machine.start, pid)
            group = groups.get(info['kind'], self.others)
            group.append(info)
            if group is self.clients:
                info['members'] = _subtree(pid, children)
                seen.update(info['members'])
            else:
                waiting += sorted(children.get(pid, []), reverse=True)

    def kind(self):
        if len(self.clients) == 1:
            return self.clients[0]['kind']
        return 'unknown' if self.clients or self.others or self.headless else 'none'


def family(machine, pane_pids, children=None):
    """``{pid: start token}`` of the client's helpers: all below it, and what is left in the pane's terminal session after its parent
    ended. A daemon with a session of its own and whatever else the pane's shell runs are not among them."""
    children = children_map(machine) if children is None else children
    pane = Pane(machine, pane_pids, children)
    if len(pane.clients) > 1:
        return {}
    client = {item['pid'] for item in pane.clients}
    below = set(pane.clients[0]['members']) if client else set()
    roots = set(pane.pane_pids)
    outside = {pid for root in roots for pid in _subtree(root, children)} - below
    found = set(below)
    found.update(pid for pid in _try(machine.pids, default=[])
                 if pid not in outside and _try(machine.session, pid) in roots)
    found -= client | roots
    return {pid: start for pid in found if (start := _try(machine.start, pid)) is not None}


def read_json(path, limit=65536):
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size > limit:
            return {}
        return _json_object(path.read_text())
    except (OSError, ValueError):
        return {}


def tail_records(path, size=262144):
    """The JSON objects on the lines in the last ``size`` bytes."""
    try:
        with open(path, 'rb') as handle:
            handle.seek(max(0, handle.seek(0, os.SEEK_END) - size))
            data = handle.read()
    except OSError:
        return []
    return [_json_object(line) for line in data.decode('utf-8', 'replace').splitlines()]


def observe(machine, kind, client, workspace, now_wall):
    """What a live client and its files say: the process part of an agent's view. ``turn`` is running, idle or unknown."""
    pid, start = client['pid'], client['start']
    env = _try(machine.environ, pid) or {}
    claude = kind == 'claude'
    home = Path(env.get('CLAUDE_CONFIG_DIR' if claude else 'CODEX_HOME') or Path(env.get('HOME') or Path.home()) / f'.{kind}')
    options = (claude_options if claude else codex_options)(client['program'])
    turn, transcript, model, conversation, source = 'unknown', None, None, None, None
    if claude:
        session = read_json(home / 'sessions' / f'{pid}.json')
        if session.get('pid') == pid and str(session.get('procStart', start)) == str(start):
            turn = {'busy': 'running', 'idle': 'idle'}.get(str(session.get('status')), turn)
            if UUID.fullmatch(str(session.get('sessionId'))):
                conversation, source = session['sessionId'], 'client session file'
    else:
        for item in map(Path, _try(machine.open_files, pid) or []):
            if item.name.startswith('rollout-') and item.suffix == '.jsonl':
                transcript = item
            if item.parent.name == 'thread-writer-locks' and (match := UUID.search(item.stem)):
                conversation, source = match[0], 'client lock file'
        if transcript is None and conversation:
            transcript = min((home / 'sessions').glob(f'*/*/*/rollout-*-{conversation}*.jsonl'), default=None)
    if conversation is None:
        marker = read_json(Path(workspace) / '.qorqut/terminal-chat.json')
        if marker.get('pid') == pid and str(marker.get('started')) == str(start) and UUID.fullmatch(str(marker.get('session_id'))):
            conversation, source = marker['session_id'], 'hook marker'
        elif options['resume']:
            conversation, source = options['resume'], 'command line'
    if claude and conversation:
        transcript = min((home / 'projects').glob(f'*/{conversation}.jsonl'), default=None)
    if claude and transcript:
        for record in reversed(tail_records(transcript, 65536)):
            message = record.get('message')
            if record.get('type') == 'assistant' and isinstance(message, dict) and isinstance(message.get('model'), str):
                model = message['model']
                break
        if turn == 'unknown':
            turn = 'running' if now_wall - transcript.stat().st_mtime < 10 else 'idle'
    elif transcript:
        for record in tail_records(transcript):
            payload = record.get('payload') if isinstance(record.get('payload'), dict) else {}
            if record.get('type') == 'turn_context' and isinstance(payload.get('model'), str):
                model = payload['model']
            elif record.get('type') == 'event_msg' and payload.get('type') in ('task_started', 'turn_started'):
                turn = 'running'
            elif record.get('type') == 'event_msg' and payload.get('type') in ('task_complete', 'turn_complete', 'turn_aborted'):
                turn = 'idle'
    return {'conversation_process': conversation, 'conversation_source': source, 'turn': turn, 'observed_model': model,
            'transcript': str(transcript) if transcript else None, 'model': options['model'], 'effort': options['effort']}


def _state_file(paths, agent_id, name):
    try:
        from qorqut.managed_runtime import state
        return state.agent_state(paths, agent_id) / name
    except (ValueError, ImportError):
        return None


def _mode_file(paths, agent_id):
    return _state_file(paths, agent_id, MODE_FILE)


def leftovers(paths, view):
    """The agent's files that only served terminals; a shell file without the generator's header is not ours."""
    found = []
    for name in ('.qorqut/agent-shell.bash', '.qorqut/zsh/.zshenv', '.qorqut/zsh/.zshrc'):
        path = Path(view['workspace']) / name
        if path.is_symlink() or not path.is_file():
            continue
        first = (_try(lambda: path.read_text(errors='replace').splitlines()) or [''])[0]
        if first.startswith('# Generated Qorqut agent shell'):
            found.append(str(path))
    mode = _mode_file(paths, view['agent_id'])
    if mode is not None and mode.is_file() and not mode.is_symlink():
        found.append(str(mode))
    return found


def _read_options(path):
    value = read_json(path, 4096) if path else {}
    return {key: value.get(key) for key in OPTION_KEYS}


def stored_options(paths, agent_id):
    try:
        from qorqut.managed_runtime import options
        return options.read(paths, agent_id).public()
    except ImportError:
        return _read_options(_state_file(paths, agent_id, 'options.json'))


def write_options(paths, agent_id, client, model, effort):
    """An option the client was started without keeps its stored value."""
    changes = {key: value for key, value in zip(OPTION_KEYS, (client, model, effort)) if value or key == 'client'}
    try:
        from qorqut.managed_runtime import options
    except ImportError:
        return _write_options_fallback(paths, agent_id, changes)
    try:
        return options.write(paths, agent_id, **changes).public()
    except ValueError as error:
        raise CutoverError('options_refused', f'The options file refused {sorted(changes)}: {error}') from error
    except OSError as error:
        raise CutoverError('options_not_written', f'The options file could not be written: {error}') from error


def _write_options_fallback(paths, agent_id, changes):
    """For a build without managed_runtime/options.py: the same JSON at the same path."""
    path = _state_file(paths, agent_id, 'options.json')
    if path is None:
        raise CutoverError('options_not_written', 'The agent state folder could not be derived')
    merged = {**_read_options(path), **changes}
    # The options reader accepts only a private file, which on Windows takes an access list and not a mode.
    _private_files.make_private_directory(path.parent, parents=True)
    _private_files.replace_entry(path.parent, path.name, json.dumps({'schema_version': 1, **merged}).encode('utf-8'))
    return merged


def shared_processes(machine):
    """Codex's app-server daemons of this user. Every window of a Codex home shares them, so they are only reported."""
    me = _processes.user_id()
    found = []
    for pid in _try(machine.pids, default=[]):
        argv = _try(machine.argv, pid) or []
        if 'app-server' not in argv or Path(argv[0]).name != 'codex':
            continue
        role = 'server' if '--managed-daemon' in argv else 'update-loop' if 'pid-update-loop' in argv else None
        if role is None or me is not None and _try(machine.owner, pid, default=me) != me:
            continue
        parts = Path(argv[0]).parts
        found.append({'kind': 'codex-app-server-daemon', 'role': role, 'pid': pid, 'parent': _try(machine.parent, pid),
                      'started': _try(machine.start, pid), 'note': SHARED_SENTENCE,
                      'codex_home': str(Path(*parts[:parts.index('packages')])) if 'packages' in parts else None})
    return found


def survey(paths, env, *, machine=None, tmux_factory=None, socket=None, folder=None, now_wall=None):
    """Changes nothing. The keys of an agent's view that begin with ``_`` are for apply and are not printed."""
    machine = machine or Machine()
    now_wall = time.time() if now_wall is None else now_wall
    allowed = own_sockets(env)
    if socket is not None and socket not in allowed:
        raise CutoverError('foreign_tmux_server', f'tmux socket {socket!r} is not this installation\'s own ({", ".join(allowed)}); '
                           'nothing was touched')
    folder = tmux_folder(paths.instance_root, env, folder)
    agents = read_agents(paths)
    owners = {agent['session']: agent['agent_id'] for agent in agents}
    servers, owner_sessions, other_sessions, entries = [], [], [], {}
    for name in allowed if socket is None else [socket]:
        tmux = tmux_factory(name) if tmux_factory else Tmux(name, folder, env=env)
        sessions = tmux.sessions()
        servers.append({'socket': name, 'folder': folder, 'running': sessions is not None, 'tmux_installed': not tmux.missing})
        for item in sessions or []:
            if item['name'] in owners:
                entries[owners[item['name']]] = tmux, item['id']
            else:
                (owner_sessions if re.fullmatch(r'global__workspace(-\d+)?', item['name']) else other_sessions).append(
                    {'socket': name, 'session': item['name']})
    children = children_map(machine)
    return {'servers': servers, 'owner_shell_sessions': owner_sessions, 'other_sessions': other_sessions,
            'agents': [_describe(paths, agent, entries.get(agent['agent_id']), machine, now_wall, children) for agent in agents],
            'shared_processes': shared_processes(machine)}


def _describe(paths, agent, entry, machine, now_wall, children):
    view = {**agent, 'session_present': entry is not None, 'socket': entry[0].socket if entry else None, 'client': 'none',
            **dict.fromkeys(('pid', 'started', 'command', 'cwd', 'conversation_process', 'conversation_source', 'model', 'effort',
                             'observed_model', 'transcript', 'turn', '_client')),
            'other_processes': [], 'problems': [], 'warnings': [], 'stored_options': stored_options(paths, agent['agent_id']),
            'leftovers': leftovers(paths, agent), '_pane_pids': [], '_session_id': entry[1] if entry else None}
    if entry:
        panes = view['_pane_pids'] = list(entry[0].pane_pids(entry[1]))
        pane = Pane(machine, panes, children)
        kind = view['client'] = pane.kind()
        view['other_processes'] = _command_lines(pane, 120)
        if len(pane.clients) > 1:
            view['problems'].append('more_than_one_client: ' + ', '.join(str(item['pid']) for item in pane.clients))
        elif kind == 'unknown':
            view['problems'].append('unrecognised_process_in_pane')
        elif kind == 'none':
            view['helpers'] = [{'pid': pid, 'name': _name(machine, pid)} for pid in sorted(family(machine, panes, children))]
            if view['helpers']:
                view['warnings'].append('leftover process(es) of an ended client: '
                                        + ', '.join(f'pid {item["pid"]} ({item["name"]})' for item in view['helpers']))
        else:
            client = view['_client'] = pane.clients[0]
            view.update(pid=client['pid'], started=client['start'], command=' '.join(client['argv'])[:300],
                        cwd=_try(machine.cwd, client['pid']), **observe(machine, kind, client, agent['workspace'], now_wall))
            _check(view)
    view['plan'] = _plan(view)
    return view


def _command_lines(pane, width):
    return [' '.join(info['argv'])[:width] for info in pane.others + pane.headless]


def _name(machine, pid):
    return _try(machine.comm, pid) or '?'


def _check(view):
    problems, warn, client = view['problems'], view['warnings'].append, view['client']
    if view['cwd'] is None:
        problems.append('client_working_folder_unreadable')
    else:
        folder, workspace = os.path.realpath(view['cwd']), os.path.realpath(view['workspace'])
        if folder != workspace and not folder.startswith(workspace + os.sep):
            problems.append(f'client_not_in_agent_workspace: {view["cwd"]}')
    stored, live = view['conversation_db'], view['conversation_process']
    if stored and live and stored != live:
        problems.append(f'conversation_mismatch: database {stored}, process {live}')
    if view['db_client'] not in (None, client):
        warn(f'database selection is a {view["db_client"]} conversation but a {client} client runs; the recorded client is {client}')
    if not stored:
        warn('the database has no selected conversation for this agent; the managed session will start a new one')
    elif not live:
        warn('the conversation of the running client could not be read from the process')
    if CLIENTS.get(view['profile_runtime'], client) != client:
        warn(f'the profile says {view["profile_runtime"]} but {client} runs; the options file records {client}')
    if view['turn'] == 'running':
        warn('a turn is running')
    if client == 'claude' and live and not view['transcript']:
        warn('no transcript file is found yet for this conversation (no turn so far?): the conversation cannot be resumed')


def _plan(view):
    steps = []
    if view['client'] in CLIENTS.values():
        steps += ['write options ' + ', '.join(f'{key}={view[key]}' for key in OPTION_KEYS if view[key]),
                  f'end {view["client"]} pid {view["pid"]} with SIGTERM'
                  + (' after the running turn finishes (or --force)' if view['turn'] == 'running' else '')]
    elif view['client'] == 'unknown':
        steps.append('refuse: the pane holds something that is not this agent\'s client')
    elif view['session_present']:
        steps.append('no client runs in the session: nothing to record')
        if view['helpers']:
            steps.append(f'end {len(view["helpers"])} leftover process(es) of the ended client')
    if view['session_present']:
        steps.append('end the tmux session')
    if view['leftovers']:
        steps.append(f'remove {len(view["leftovers"])} terminal-only file(s)')
    return steps or ['nothing to do']


def refusals(view, *, force, allow_mismatch):
    problems = [item for item in view['problems'] if not (allow_mismatch and item.split(':')[0] == 'conversation_mismatch')]
    if view['session_present'] and view['client'] == 'none' and view['other_processes'] and not force:
        problems.append('other_processes_in_pane: ' + '; '.join(view['other_processes'])[:200])
    return problems


def _running(machine, tokens):
    return {pid: token for pid, token in tokens.items() if machine.alive(pid, token)}


def _wait_gone(machine, tokens, seconds, poll):
    """What still runs of ``tokens`` after at most ``seconds``."""
    deadline = machine.now() + seconds
    while (left := _running(machine, tokens)) and machine.now() < deadline:
        machine.sleep(poll)
    return left


def _kill(machine, stuck, done, seconds, poll):
    killed = []
    for pid, token in stuck.items():
        # Checked right before its own kill: the kills before it take time, and a freed pid can be another process by now.
        if machine.alive(pid, token):
            _try(machine.kill, pid)
            killed.append(pid)
    if killed:
        done.append(f'SIGKILL to {killed} (--force)')
    return _wait_gone(machine, stuck, seconds, poll)


def _asked(names):
    return (f'SIGTERM to {len(names)} leftover process(es) of the client: '
            + ', '.join(f'pid {pid} ({name})' for pid, name in names.items()))


def end_orphans(machine, view, done, *, force, poll, term_wait, kill_wait=10.0):
    """End the helpers of a client that an earlier run ended."""
    members = family(machine, view['_pane_pids'])
    if not members:
        return
    names = {pid: _name(machine, pid) for pid in members}
    for pid, token in members.items():
        if machine.alive(pid, token):
            _try(machine.terminate, pid)
    done.append(_asked(names))
    stuck = _wait_gone(machine, members, term_wait, poll)
    if stuck and not force:
        raise CutoverError('client_did_not_end', f'leftover process(es) of the client {list(stuck)} did not end within '
                           f'{term_wait:g} s of SIGTERM; re-run with --force to kill them')
    if stuck and _kill(machine, stuck, done, kill_wait, poll):
        raise CutoverError('client_did_not_end', f'leftover process(es) {list(stuck)} are still running after SIGKILL')


def end_client(machine, view, done, *, force, wait_seconds, poll, term_wait=30.0, kill_wait=10.0, child_grace=3.0):
    """Times are in seconds; helpers get ``child_grace`` to end after their client before they are asked to. ``done`` grows step by
    step, so that it is right after a failure too."""
    client, kind = view['_client'], view['client']
    pid, start = client['pid'], client['start']
    tokens = {pid: start, **{item: _try(machine.start, item) for item in client['members'] if item != pid},
              **family(machine, view['_pane_pids']), pid: start}
    if view['turn'] == 'running' and force:
        done.append('turn in progress cut off (--force)')
    elif view['turn'] == 'running':
        deadline = machine.now() + wait_seconds
        while view['turn'] == 'running':
            if machine.now() >= deadline:
                raise CutoverError('turn_in_progress', f'a turn is still running after {wait_seconds:g} s; nothing was ended '
                                   '(wait longer with --wait-seconds, or end it anyway with --force)')
            machine.sleep(poll)
            view['turn'] = observe(machine, kind, client, view['workspace'], time.time())['turn']
        done.append('turn finished')
    if not machine.alive(pid, start):
        raise CutoverError('client_changed', f'process {pid} is no longer the client that was inspected; nothing was signalled')
    again = classify(machine, pid)
    if again['kind'] not in CLIENTS.values() or again['argv'] != client['argv']:
        raise CutoverError('client_changed', f'process {pid} no longer runs the inspected command; nothing was signalled')
    machine.terminate(pid)
    done.append(f'SIGTERM to pid {pid}')
    deadline, names, gone_at = machine.now() + term_wait, {}, None
    while True:
        gone = not machine.alive(pid, start)
        if gone:
            # Finds the helpers that started after the survey, by their terminal session.
            for item, token in family(machine, view['_pane_pids']).items():
                tokens.setdefault(item, token)
        if gone and not _running(machine, tokens) or machine.now() >= deadline:
            break
        if gone:
            gone_at = machine.now() if gone_at is None else gone_at
            if machine.now() - gone_at >= child_grace:
                for item in _running(machine, tokens):
                    if item not in names:
                        names[item] = _name(machine, item)
                        _try(machine.terminate, item)
        machine.sleep(poll)
    if names:
        done.append(_asked(names))
    stuck = _running(machine, tokens)
    if stuck and not force:
        raise CutoverError('client_did_not_end', f'{kind} pid {pid} did not end within {term_wait:g} s of SIGTERM '
                           f'(still running: {list(stuck)}); re-run with --force to kill it')
    if stuck and _kill(machine, stuck, done, kill_wait, poll):
        raise CutoverError('client_did_not_end', f'{kind} pid {pid} is still running after SIGKILL')
    done.append('client gone (pid and start time verified)')


def apply_agent(paths, view, machine, tmux, outcome, *, force, wait_seconds, poll, keep_mode_files, allow_mismatch, term_wait=30.0):
    """Adds each step to ``outcome['done']`` or ``outcome['skipped']`` as it happens; stops with CutoverError."""
    done = outcome['done']
    problems = refusals(view, force=force, allow_mismatch=allow_mismatch)
    if problems:
        raise CutoverError('refused', '; '.join(problems))
    if view['client'] in CLIENTS.values():
        write_options(paths, view['agent_id'], view['client'], view['model'], view['effort'])
        done.append('options written')
        end_client(machine, view, done, force=force, wait_seconds=wait_seconds, poll=poll, term_wait=term_wait)
    elif view['session_present']:
        outcome['skipped'].append('no client in the session')
        end_orphans(machine, view, done, force=force, poll=poll, term_wait=term_wait)
    if view['session_present']:
        done.append(_end_session(machine, tmux, view, force))
    done += _remove_leftovers(paths, view, keep_mode_files)


def _end_session(machine, tmux, view, force):
    ident = view['_session_id']
    if (ident, view['session']) not in ((item['id'], item['name']) for item in tmux.sessions() or []):
        return 'tmux session already gone'
    pane = Pane(machine, tmux.pane_pids(ident))
    if pane.clients:
        raise CutoverError('client_still_running', 'a client is still running in the session; the session was not ended')
    rest = _command_lines(pane, 100)
    if rest and not force:
        raise CutoverError('other_processes_in_pane', f'the session still holds: {"; ".join(rest)} (end them, or use --force)')
    tmux.kill_session(ident)
    return 'tmux session ended'


def _remove_leftovers(paths, view, keep_mode_files):
    done = []
    for name in leftovers(paths, view):
        if keep_mode_files and Path(name).name == MODE_FILE:
            continue
        try:
            Path(name).unlink()
            done.append(f'removed {name}')
        except FileNotFoundError:
            pass
        except OSError as error:
            raise CutoverError('leftover_not_removed', f'{name} could not be removed: {error}') from error
    folder = Path(view['workspace']) / '.qorqut/zsh'
    try:
        folder.rmdir()
        done.append(f'removed {folder}')
    except OSError:
        pass
    return done


def _write_record(path, document):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = path.with_name(path.name + '.tmp')
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, 'O_BINARY', 0), 0o600)
    with os.fdopen(descriptor, 'w') as handle:
        json.dump(document, handle, indent=1, sort_keys=True)
    os.replace(temporary, path)


def run_apply(paths, env, *, only=None, force=False, wait_seconds=300.0, poll=2.0, keep_mode_files=False, allow_mismatch=False,
              machine=None, tmux_factory=None, socket=None, folder=None, term_wait=30.0, lock=True, record=True, switching=False):
    """``switching`` is only for the service's own switch in Settings, which runs this while the setting still says terminal."""
    if not switching and runtime_mode.is_terminal(paths):
        raise CutoverError('terminal_mode_chosen', TERMINAL_CHOSEN)
    machine = machine or Machine()
    owner = InstanceOwnership(paths).acquire() if lock else None
    try:
        views = [view for view in survey(paths, env, machine=machine, tmux_factory=tmux_factory, socket=socket, folder=folder)['agents']
                 if only in (None, view['agent_id'])]
        if only is not None and not views:
            raise CutoverError('unknown_agent', f'No registered agent has the id {only}')
        stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')
        path = Path(paths.runtime) / 'managed-cutover' / f'{stamp}-apply.json' if record else None
        document = {'started': stamp, 'only': only, 'force': force, 'results': [], 'stopped_at': None}
        make = tmux_factory or (lambda name: Tmux(name, tmux_folder(paths.instance_root, env, folder), env=env))
        failed = None
        for view in views:
            outcome = {'done': [], 'skipped': []}
            result = {**{key: view[key] for key in ('agent_id', 'name', 'client', 'pid', 'conversation_db', 'conversation_process',
                                                    'model', 'effort', 'transcript')}, **outcome, 'status': 'not_attempted'}
            if failed is None:
                try:
                    apply_agent(paths, view, machine, make(view['socket']) if view['socket'] else None, outcome, force=force,
                                wait_seconds=wait_seconds, poll=poll, keep_mode_files=keep_mode_files,
                                allow_mismatch=allow_mismatch, term_wait=term_wait)
                    result['status'] = 'done' if any(outcome.values()) else 'nothing_to_do'
                except CutoverError as error:
                    result['status'], result['error'] = 'failed', {'code': error.code, 'message': error.message}
                    failed = {'agent_id': view['agent_id'], 'name': view['name'], **result['error']}
            document['results'].append(result)
            if path:
                _write_record(path, document)
        document.update(stopped_at=failed, shared_processes=shared_processes(machine), record=str(path) if path else None)
        if path:
            _write_record(path, document)
        return document
    finally:
        if owner is not None:
            owner.release()


def _render_shared(items, verb):
    if not items:
        return []
    names = ', '.join(f'pid {item["pid"]} ({item["role"]})' for item in items)
    home = items[0].get('codex_home')
    return ['', f'Codex background server {verb}: {names}' + (f', home {home}' if home else ''), '  ' + SHARED_SENTENCE]


def render_inspect(state):
    lines = [f'tmux socket {server["socket"]}: ' + ('server running' if server['running'] else 'no server running')
             for server in state['servers']]
    for view in state['agents']:
        present = view['session_present']
        if not present and not view['leftovers'] and view['client'] == 'none':
            continue
        lines += ['', f'{view["name"]} ({view["agent_id"]}), {view["scope"]}, profile runtime {view["profile_runtime"] or "-"}',
                  f'  tmux session {view["session"]}: ' + ('present' if present else 'not present')]
        if present:
            lines.append(f'  client: {view["client"]}' + (f', pid {view["pid"]}' if view['pid'] else ''))
            if view['command']:
                lines.append(f'  command: {view["command"]}')
            lines += [f'  conversation: database {view["conversation_db"] or "-"}; process {view["conversation_process"] or "-"}'
                      + (f' ({view["conversation_source"]})' if view['conversation_source'] else ''),
                      f'  model: {view["model"] or "not given"}'
                      + (f' (last used {view["observed_model"]})' if view['observed_model'] else '')
                      + f'; effort: {view["effort"] or "not given"}; turn: {view["turn"] or "-"}']
        for label, key in (('problem', 'problems'), ('warning', 'warnings'), ('apply would', 'plan')):
            lines += [f'  {label}: {item}' for item in view[key]]
    lines += _render_shared(state.get('shared_processes'), 'running')
    for label, key in (('owner shell sessions (not agents, left alone): ', 'owner_shell_sessions'),
                       ('other sessions in this tmux server (left alone): ', 'other_sessions')):
        if state[key]:
            lines += ['', label + ', '.join(item['session'] for item in state[key])]
    return '\n'.join(lines).strip()


def render_apply(document):
    lines, ended = [], []
    for result in document['results']:
        done = result.get('done', [])
        lines += [f'{result["name"]}: {result["status"]}', *(f'  done: {item}' for item in done),
                  *(f'  skipped: {item}' for item in result.get('skipped', []))]
        if result.get('error'):
            lines.append(f'  FAILED: {result["error"]["code"]}: {result["error"]["message"]}')
        if any(item.startswith(('client gone', 'tmux session ended')) for item in done):
            ended.append(result['name'])
    if document['stopped_at']:
        lines += ['', f'Stopped at {document["stopped_at"]["name"]}; later agents were not touched. Fix the cause and run again: '
                  'agents already done are skipped.']
        if ended:
            lines.append(f'Already ended earlier in this run, and staying ended ({", ".join(ended)}): the tool goes agent by agent and is '
                         'safe to run again; it is not all-or-nothing.')
    elif document['results']:
        lines += ['', 'All agents are cut over. The conversations stay in the database; the first input to each agent resumes its '
                  'conversation.']
    lines += _render_shared(document.get('shared_processes'), 'still running')
    if document.get('record'):
        lines.append(f'Record: {document["record"]}')
    return '\n'.join(lines)


def main(argv=None, *, env=None, machine=None, tmux_factory=None):
    parser = command_parser(__doc__)
    parser.add_argument('--json', action='store_true', help='print one JSON document instead of the plain summary')
    parser.add_argument('--only', metavar='AGENT_ID', help='apply to this one agent only')
    parser.add_argument('--dry-run', action='store_true', help='apply: report what would be done and change nothing (same as inspect)')
    parser.add_argument('--force', action='store_true',
                        help='apply: end a client that has a turn running, kill one that ignores SIGTERM, end a pane that holds other processes')
    parser.add_argument('--wait-seconds', type=float, default=300.0, metavar='N', help='apply: how long to wait for a running turn (default 300)')
    parser.add_argument('--allow-conversation-mismatch', action='store_true',
                        help='apply: go on although the process and the database name different conversations (the database one is resumed)')
    parser.add_argument('--keep-mode-files', action='store_true', help='apply: leave each agent\'s mode.json in place')
    parser.add_argument('--tmux-socket', help='the installation\'s own socket name (refused when it is not the configured one)')
    parser.add_argument('--tmux-tmpdir', help='the folder holding the installation\'s tmux sockets (default: TMUX_TMPDIR, or <root>/.run)')
    options = parser.parse_args(argv)
    env, failure = dict(os.environ if env is None else env), None
    try:
        paths = instance_paths_from_arguments(options, required=())
        common = dict(machine=machine, tmux_factory=tmux_factory, socket=options.tmux_socket, folder=options.tmux_tmpdir)
        if options.command == 'inspect' or options.dry_run:
            state = survey(paths, env, **common)
            state['agents'] = [{key: value for key, value in view.items() if not key.startswith('_')}
                               for view in state['agents'] if options.only in (None, view['agent_id'])]
            payload, text = {'ok': True, 'mode': 'inspect', **state}, render_inspect(state)
        else:
            document = run_apply(paths, env, only=options.only, force=options.force, wait_seconds=options.wait_seconds,
                                 keep_mode_files=options.keep_mode_files, allow_mismatch=options.allow_conversation_mismatch, **common)
            payload, text = {'ok': not document['stopped_at'], 'mode': 'apply', **document}, render_apply(document)
    except (CutoverError, DomainError) as error:
        failure = error.code, str(error)
        if error.code in ('instance_in_use', 'service_running'):
            failure = 'service_running', 'The service owns this installation; stop it first'
    except (OSError, sqlite3.Error, ValueError) as error:
        failure = 'invalid_request', str(error)
    if failure:
        payload, text = {'ok': False, 'error': dict(zip(('code', 'message'), failure))}, ': '.join(failure)
    print(json.dumps(payload, indent=1, sort_keys=True) if options.json else text)
    return 0 if payload['ok'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
