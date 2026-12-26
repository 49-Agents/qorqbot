"""Host tmux terminals of agents that run Claude Code: registered targets only, never a caller's command."""

from contextlib import nullcontext
from functools import partial
import hashlib
import json
import logging
import os
from pathlib import Path
import shlex
import threading
import time
from uuid import uuid4

from qorqut.managed_runtime import clients, mode, models, options
from qorqut.native_chat.contracts import (InputRequest, NativeChatError, OwnerInputOutcome, STATE_SUBMITTED,
                                          STATE_UNCERTAIN, TYPE_DIRECT)
from qorqut.transport import terminal_composer
from qorqut_operations.contracts import DomainError
from qorqut_system import platform as _platform
from qorqut_system import private_files as _private_files
from qorqut_system import processes as _processes

SHELLS = frozenset({'bash', 'zsh', 'sh', 'fish'})
CLIENT_PROCESSES = {'claude': frozenset({'claude', 'claude.exe'})}
CLIENT_NAMES = {'claude': 'Claude Code'}
NATIVE_ONLY = 'Terminal control currently requires native host execution'
CLAUDE_ONLY = 'Only Claude Code agents can run in terminals.'
TERMINAL_MODE_OFF = 'Agents run as managed sessions on this installation.'
READY_SECONDS = 30.0
MAX_OWNER_INPUT_CHARS = 17000
PASTE_VERIFY_ATTEMPTS, PASTE_VERIFY_INTERVAL = 10, .2
NOT_READY = {'text': 'composer_not_empty', 'busy': 'composer_busy', 'modal': 'composer_modal'}


class OwnerInputDeferred(Exception):
    """Nothing was typed; ``reason`` is a stable status code."""

    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


def _unavailable(message):
    return DomainError('operation_unavailable', message)


def _is_dev(row):
    value = row.get('profile_json') if isinstance(row, dict) else None
    data = json.loads(value) if isinstance(value, str) else value
    return isinstance(data, dict) and (data.get('role') or {}).get('id') == 'dev'


def start_flags(paths, profile) -> str:
    """Shell-quoted words with a leading space, or ''."""
    chosen = options.read(paths, profile['agent_id'])
    model, effort = clients.role_launch_choice(
        clients.CLAUDE, options.profile_role(profile),
        chosen.model if models.fits(clients.CLAUDE, chosen.model) else None, chosen.effort)
    return ''.join(f' {shlex.quote(word)}' for word in clients.launch_arguments(clients.CLAUDE, model, effort))


def _stat(pid):
    """Stat fields after the command name: [2] group, [3] session, [4] tty, [5] the tty's foreground group, [19] start ticks."""
    return _processes.fields(pid, terminal=True)


def _foreground(stat):
    group = int(stat[5])
    if group <= 0:
        raise ValueError('No foreground process')
    return group


def _scan(look):
    """Each true ``look(pid)``; a process that vanishes meanwhile is passed over."""
    for pid in _processes.pids():
        try:
            found = look(pid)
        except PermissionError:
            if _platform.family() == 'mac':
                raise
        except (OSError, ValueError, IndexError):
            continue
        else:
            if found:
                yield found


def _descends(pid, ancestor):
    for _ in range(24):
        if pid == ancestor:
            return True
        pid = _processes.parent_pid(pid)
        if pid <= 1:
            break
    return False


def _pane(broker, session, layout, splits=-1):
    """With ``splits`` the last field may itself hold bars."""
    code, output = broker.tmux('list-panes', '-t', '=' + session, '-F', layout)
    lines = output.strip().splitlines()
    if code or len(lines) != 1:
        raise _unavailable('Expected exactly one registered terminal pane')
    fields = lines[0].split('|', splits)
    if len(fields) != layout.count('|') + 1:
        raise _unavailable('Invalid terminal observation')
    return fields


def _physical(path):
    return os.path.realpath(os.fspath(path), strict=True)


def _require_agent_folder(snap, workspace):
    """Only in the agent's own folder do the shell's client wrappers apply."""
    pid = snap.get('foreground_pid')
    try:
        if type(pid) is not int or pid <= 0 or workspace is None:
            raise ValueError('No foreground shell to inspect')
        here, root = _physical(_processes.cwd(pid)), _physical(workspace)
    except (OSError, ValueError) as exc:
        raise _unavailable("Cannot verify which folder the agent's terminal is in, so nothing was started. Return the "
                           "agent terminal to its own folder, then press Start again.") from exc
    if here != root:
        raise DomainError('invalid_transition', f"The agent's terminal is not in the agent's own folder ({root}). Return it to "
                          "that folder before pressing Start; Qorqbot does not change folders or type commands for you.")


class AgentTerminalBackend:
    def __init__(self, terminals, *, timeout=30, sleep=time.sleep, screen_settle=.15, paste_settle=.3, submit_settle=1.0,
                 ready=None, clock=time.monotonic):
        """Times are seconds. ``ready(client)``: that CLI is installed and signed in."""
        self.terminals, self.runtime = terminals, terminals.runtime
        self.timeout, self.sleep = timeout, sleep
        self.screen_settle, self.paste_settle, self.submit_settle = screen_settle, paste_settle, submit_settle
        self._ready_source, self._clock, self._ready_seen = ready, clock, None
        self._owner_locks = {}

    @property
    def _native(self):
        return getattr(self.runtime, 'native_chat', None)

    def _exclusive(self, agent_id):
        """Shared with Chat sends, selection, reconnect and raw terminal input."""
        return nullcontext() if self._native is None else self._native.arbiter.locks(agent_id)

    def require_terminal_mode(self):
        if not mode.is_terminal(getattr(self.runtime, 'paths', None)):
            raise DomainError('terminal_mode_off', TERMINAL_MODE_OFF)

    def _client_ready(self, client):
        now = self._clock()
        if self._ready_seen is None or now - self._ready_seen[0] > READY_SECONDS:
            ready = self._ready_source or options.ready_function()
            self._ready_seen = now, {name: bool(ready(name)) for name in clients.CLIENTS}
        return self._ready_seen[1].get(client, False)

    def terminal_client(self, row):
        try:
            client = options.effective_client(getattr(self.runtime, 'paths', None), row['agent_id'], row, self._client_ready)
        except (LookupError, TypeError):
            return None
        return 'claude' if client == clients.CLAUDE else None

    def require_client(self, row):
        client = self.terminal_client(row)
        if client is None:
            raise DomainError('unsupported_runtime', CLAUDE_ONLY)
        return client

    def selected_client(self, row):
        from qorqut.native_chat import selection
        self.require_terminal_mode()
        if self.terminal_client(row) is None:
            return None
        with self.runtime.database.read() as uow:
            chosen = selection.selected(uow.connection, row['agent_id'])
        return 'claude' if chosen is not None and chosen.provider == 'claude' else None

    def selected(self, row):
        """``(broker, key, session, workspace, project)``."""
        self.require_terminal_mode()
        project = None
        execution = self.terminals.execution(project)
        broker = execution.broker
        if execution.target_identity is not None or broker is not self.terminals.broker:
            raise _unavailable(NATIVE_ONLY)
        if broker is None or not broker.tmux_available():
            raise _unavailable('Host tmux is unavailable')
        return broker, *self.terminals.binding(row, broker), project

    def snapshot(self, row, *, client=None):
        """``client`` names the one to verify instead of the agent's own."""
        self.require_terminal_mode()
        selected = client or self.terminal_client(row)
        client = selected or 'claude'
        native = self._native
        common = {'selection_revision': native.attachment.revision(row['agent_id']) if native is not None else None,
                  **({'client': selected} if selected else {})}
        broker, _, session, _, _ = self.selected(row)
        if not broker.session_alive(session):
            return {'state': 'absent', **common}
        server_pid, session_id, pane_id, pane_pid, command, _ = _pane(
            broker, session, '#{pid}|#{session_id}|#{pane_id}|#{pane_pid}|#{pane_current_command}|#{pane_tty}')

        def is_client(pid):
            if _processes.process_group(pid) != foreground or _processes.name(pid) not in CLIENT_PROCESSES[client]:
                return False
            # Readable arguments are part of the proof; only the client's own are asked, since macOS refuses a helper's.
            _processes.cmdline(pid)
            return True

        try:
            foreground = _foreground(_stat(int(pane_pid)))
            started = _processes.start_token(foreground)
            verified = any(_scan(is_client))
        except (OSError, IndexError, ValueError) as exc:
            raise _unavailable('Cannot identify the foreground terminal process') from exc
        if verified:
            command = client
        elif selected and command not in SHELLS:
            command = 'unrecognized'
        return {'foreground_pid': foreground, 'foreground_started': started, 'state': 'present', 'server_pid': server_pid,
                'session_id': session_id, 'pane_id': pane_id, 'pane_pid': pane_pid, 'command': command, **common}

    def pane_observation(self, row, client):
        """``kind``: ``shell`` (the pane's own shell alone in the foreground), ``client`` (exactly one, below that shell) or ``other``."""
        broker, _, session, _, _ = self.selected(row)
        if not broker.session_alive(session):
            return {'state': 'absent'}
        session_id, pane_id, shell, command, title = _pane(
            broker, session, '#{session_id}|#{pane_id}|#{pane_pid}|#{pane_current_command}|#{pane_title}', 4)
        if not shell.isdigit():
            raise _unavailable('Invalid terminal observation')
        shell = int(shell)

        def member(pid):
            # macOS answers the group alone for any process, but the terminal fields only for some.
            if _platform.family() == 'mac' and _processes.process_group(pid) != foreground:
                return None
            stat = _stat(pid)
            return (pid, stat) if int(stat[2]) == foreground else None

        try:
            own = _stat(shell)
            name = _processes.name(shell)
            foreground = _foreground(own)
            members = dict(_scan(member))
            kind, found = 'other', None
            if foreground == shell:
                if name in SHELLS and int(own[2]) == shell and set(members) == {shell}:
                    kind = 'shell'
            else:
                matches = [{'pid': pid, 'started': stat[19], 'argv': _processes.cmdline(pid)}
                           for pid, stat in sorted(members.items())
                           if (stat[3], stat[4]) == (own[3], own[4]) and _processes.name(pid) in CLIENT_PROCESSES[client]
                           and _descends(pid, shell)]
                if len(matches) == 1:
                    kind, found = 'client', matches[0]
        except (OSError, IndexError, ValueError) as exc:
            raise _unavailable('Cannot identify the foreground terminal process') from exc
        return {'state': 'present', 'session_id': session_id, 'pane_id': pane_id, 'pane_pid': shell, 'shell_started': own[19],
                'command': command, 'kind': kind, 'client': found, 'title': title}

    @staticmethod
    def validate(action, snapshot):
        present, command = snapshot['state'] == 'present', snapshot.get('command')
        problem = None
        if action == 'start':
            if snapshot['state'] != 'absent' and command not in SHELLS:
                problem = 'Start requires an absent terminal or idle shell'
        elif not present:
            problem = 'Action requires an existing terminal'
        elif action == 'ping' and command != snapshot.get('client', 'claude'):
            problem = "Direct ping requires the agent's verified foreground client"
        if problem:
            raise DomainError('invalid_transition', problem)

    def opened_snapshot(self, row, attempts=50):
        """A new pane's shell needs a moment to get a foreground process."""
        while attempts > 0:
            attempts -= 1
            try:
                return self.snapshot(row)
            except DomainError as exc:
                if (attempts == 0 or exc.code != 'operation_unavailable'
                        or not isinstance(exc.__cause__, (OSError, ValueError))):
                    raise
            self.sleep(.2)
        raise _unavailable('Cannot identify the foreground terminal process')

    def wait_ready(self, row, client='claude'):
        broker = self.selected(row)[0]
        until = time.monotonic() + self.timeout
        while time.monotonic() < until:
            try:
                snap = self.snapshot(row)
            except DomainError as exc:
                if exc.code != 'operation_unavailable' or not isinstance(exc.__cause__, OSError):
                    raise
                self.sleep(.2)
                continue
            code, screen = broker.tmux('capture-pane', '-p', '-t', snap['pane_id'], '-S', '-30')
            if not code:
                if 'Blocked by hook' in screen or 'reprepare_required' in screen:
                    raise DomainError('reprepare_required', 'Agent preparation failed')
                if snap.get('command') == client:
                    try:
                        self._ready(row, client)
                        return
                    except OwnerInputDeferred:
                        pass
            self.sleep(.2)
        raise _unavailable(f'{CLIENT_NAMES[client]} did not reach its input prompt; inspect terminal')

    def execute(self, row, action, message, expected, input_key=None):
        """``expected`` is the ``snapshot`` the owner authorized the action on."""
        self.require_terminal_mode()
        with self._exclusive(row['agent_id']):
            if self.snapshot(row) != expected:
                raise DomainError('revision_conflict', 'Terminal changed before dispatch')
            self.validate(action, expected)
            launcher = self.terminal_client(row)
            if launcher:
                self._require_runtime(expected, launcher)
            broker, key, *_ = self.selected(row)
            if action == 'ping':
                return self._ping(row, message, input_key or f'terminal-action:{uuid4()}', launcher)
            if action in ('kill', 'restart'):
                # The observed tmux id: the name may belong to a newer session by now.
                if broker.tmux('kill-session', '-t', expected['session_id'])[0]:
                    raise DomainError('operation_failed', 'Terminal termination could not be confirmed')
                broker.stop(key)
                if action == 'kill':
                    return 'Bound terminal terminated'
            return self._start_client(row, launcher, expected)[0]

    def start_agent(self, agent_id):
        self.require_terminal_mode()
        with self.runtime.database.read() as uow:
            found = uow.connection.execute(
                "SELECT * FROM agent_profiles WHERE agent_id=? AND status='active'", (agent_id,)).fetchone()
        if found is None:
            raise DomainError('not_found', 'Registered active agent was not found')
        row = dict(found)
        with self._exclusive(agent_id):
            expected = self.snapshot(row)
            self.validate('start', expected)
            launcher = self.require_client(row)
            self._require_runtime(expected, launcher)
            return {'agent_id': agent_id, 'resumed': self._start_client(row, launcher, expected)[1]}

    @staticmethod
    def _require_runtime(expected, launcher):
        if expected.get('client') != launcher:
            raise DomainError('revision_conflict', 'Agent runtime changed before dispatch')

    def _ping(self, row, message, key, client):
        try:
            result = self._native.arbiter.submit(InputRequest(row['agent_id'], TYPE_DIRECT, key, message))
        except NativeChatError as error:
            raise DomainError('not_delivered', error.message) from None
        if result.state == STATE_SUBMITTED:
            return f"Direct message submitted to {CLIENT_NAMES.get(client, 'the native client')}; processing is not confirmed"
        if result.state == STATE_UNCERTAIN:
            raise DomainError('operation_failed', 'Direct message outcome could not be confirmed')
        raise DomainError('not_delivered', f"Direct message was not typed: {result.reason or 'the native session is not ready'}")

    def _open_shell(self, row, project):
        with self.runtime.database.read() as uow:
            owner = uow.repository('installation').get('service')['owner_principal_id']
            context = self.runtime.policy.context_for(owner, project_id=None, review_project_id=None, uow=uow)
        self.terminals.open(context, project, row['agent_id'])
        snap = self.opened_snapshot(row)
        if snap.get('command') not in SHELLS:
            raise DomainError('invalid_transition', 'Terminal is not an idle shell')
        return snap

    def _start_client(self, row, launcher, expected):
        """``(message, resumed)``; only the conversation selected in ``expected`` may be resumed."""
        broker, _, session, workspace, project = self.selected(row)
        # Dev works in the owner's projects, so its terminal may be in any folder.
        dev = self.terminal_client(row) if _is_dev(row) else None
        snap = self._open_shell(row, project)
        if launcher is None:
            raise DomainError('unsupported_runtime', CLAUDE_ONLY)
        if not dev:
            _require_agent_folder(snap, workspace)
        try:
            from qorqut import agent_trust
            agent_trust.ensure(self.runtime.paths.runtime, workspace)
        except (OSError, DomainError):
            logging.getLogger(__name__).warning('Agent folder trust could not be recorded', exc_info=True)
        if not dev:
            # Last look before anything is typed: still the same idle shell, still in the agent's folder.
            now = self.snapshot(row)
            identity = ('state', 'server_pid', 'session_id', 'pane_id', 'pane_pid', 'foreground_pid', 'foreground_started')
            if now.get('command') not in SHELLS or any(now.get(key) != snap.get(key) for key in identity):
                raise DomainError('revision_conflict', 'Terminal changed before dispatch')
            _require_agent_folder(now, workspace)
        if self._native is not None:
            resumed = self._native.attachment.resume_selected(row['agent_id'], expected.get('selection_revision'))
            if resumed is not None:
                return resumed, True
        if broker.tmux('send-keys', '-t', snap['pane_id'], 'C-u')[0]:
            raise DomainError('operation_failed', 'Could not prepare shell input')
        if dev:
            broker.submit_input(session, dev)
            return 'Startup command submitted; readiness/work is not confirmed', False
        name = CLIENT_NAMES[launcher]
        broker.submit_input(session, launcher + start_flags(self.runtime.paths, row))
        self.wait_ready(row, launcher)
        broker.submit_input(session, clients.TAKE_UP_WORK)
        self.sleep(.2)
        if self.snapshot(row).get('command') != launcher:
            raise DomainError('operation_failed', f'{name} exited during its first message')
        return f'{name} started and its first message submitted; completion of its work is not implied', False

    @staticmethod
    def validate_owner_text(text):
        if type(text) is not str or not text.strip() or len(text) > MAX_OWNER_INPUT_CHARS:
            raise DomainError('validation_error', 'Owner input needs 1-17000 characters')
        if any(char < ' ' and char not in '\n\t' or '\x7f' <= char <= '\x9f' for char in text):
            raise DomainError('validation_error', 'Owner input cannot contain terminal control characters')

    def _observe(self, row, client, **reading):
        try:
            broker = self.selected(row)[0]
        except DomainError as exc:
            raise OwnerInputDeferred('terminal_unsupported' if exc.message == NATIVE_ONLY else 'terminal_unavailable') from None
        try:
            snap = self.snapshot(row, client=client)
        except DomainError:
            raise OwnerInputDeferred('terminal_unverified') from None
        if snap['state'] == 'absent':
            raise OwnerInputDeferred('terminal_absent')
        if snap.get('command') != client:
            raise OwnerInputDeferred('terminal_unverified')
        pane = snap['pane_id']
        code, meta = broker.tmux('display-message', '-p', '-t', pane,
                                 '#{pane_in_mode}|#{pane_dead}|#{cursor_flag}|#{cursor_x}|#{cursor_y}')
        fields = meta.strip().split('|')
        if code or len(fields) != 5 or not all(map(str.isdigit, fields)):
            raise OwnerInputDeferred('terminal_unreadable')
        in_mode, dead, visible, x, y = fields
        if (in_mode, dead) != ('0', '0'):
            raise OwnerInputDeferred('terminal_in_mode')
        code, screen = broker.tmux('capture-pane', '-p', '-e', '-t', pane)
        if code:
            raise OwnerInputDeferred('terminal_unreadable')
        return broker, snap, terminal_composer.read(client, screen, (int(x), int(y), visible == '1'), **reading)

    def _ready(self, row, client, allow_busy=False, replace=False):
        broker, snap, reading = self._observe(row, client, allow_busy=allow_busy, allow_text=replace)
        if reading.ready or replace and reading.state == 'editable':
            return broker, snap, reading
        raise OwnerInputDeferred('submit_interrupts' if reading.reason == 'enter_interrupts'
                                 else NOT_READY.get(reading.state, 'composer_unrecognized'))

    def owner_input(self, row, text, *, workdir, checkpoint, require_paste_echo=True, allow_busy=False, replace_composer=False):
        """``deferred`` typed nothing, ``submitted`` pressed Enter, ``uncertain`` may have typed and must never be replayed.

        ``checkpoint()`` runs once, after the checks and before the first key. ``workdir`` takes a short-lived file with the text."""
        self.validate_owner_text(text)
        client = self.selected_client(row) or self.terminal_client(row)
        if client is None:
            return OwnerInputOutcome('failed', 'unsupported_runtime')
        lock = self._owner_locks.setdefault(row['agent_id'], threading.Lock())
        if not lock.acquire(blocking=False):
            return OwnerInputOutcome('deferred', 'target_busy')
        look = partial(self._ready, row, client, allow_busy, replace_composer)
        try:
            broker, snap, first = look()
            self.sleep(self.screen_settle)
            if look()[1] != snap:
                return OwnerInputOutcome('deferred', 'screen_changing')
            try:
                checkpoint()
            except Exception:
                return OwnerInputOutcome('deferred', 'checkpoint_failed')
            if look()[1] != snap:
                return OwnerInputOutcome('deferred', 'screen_changing')
            outcome = (self._clear(look, broker, snap, first) if replace_composer else None) or self._paste(
                broker, snap['pane_id'], text, workdir) or self._submit(
                partial(self._observe, row, client, expect=text, allow_busy=allow_busy), broker, snap, first,
                require_paste_echo)
            target = hashlib.sha256(json.dumps(snap, sort_keys=True, default=str).encode()).hexdigest()
            return outcome._replace(receipt={
                'client': client, 'composer': first.fingerprint, 'target': target, **(outcome.receipt or {})})
        except OwnerInputDeferred as exc:
            return OwnerInputOutcome('deferred', exc.reason)
        finally:
            lock.release()

    def _clear(self, look, broker, snap, first):
        """None when done, else the outcome."""
        for _ in range(first.clear_passes):
            if broker.tmux('send-keys', '-t', snap['pane_id'], 'C-e', 'C-u', 'C-k')[0]:
                return OwnerInputOutcome('uncertain', 'composer_clear_failed')
            self.sleep(self.screen_settle)
            try:
                if look()[1] != snap:
                    return OwnerInputOutcome('uncertain', 'session_changed')
            except OwnerInputDeferred as exc:
                return OwnerInputOutcome('uncertain', 'composer_clear_unverified', {'clear_check': exc.reason})
        return None

    def _submit(self, look, broker, snap, first, require_echo):
        self.sleep(self.paste_settle)
        for attempt in range(1, PASTE_VERIFY_ATTEMPTS + 1):
            problem, final = None, True
            try:
                _, seen, pasted = look()
                if seen != snap:
                    problem = 'session_changed'
                elif pasted.reason == 'enter_interrupts':
                    problem = pasted.reason
                elif require_echo and (pasted.state != 'pasted' or pasted.fingerprint == first.fingerprint):
                    # The client may still be drawing the paste.
                    problem, final = pasted.reason, attempt == PASTE_VERIFY_ATTEMPTS
            except OwnerInputDeferred as exc:
                problem = exc.reason
            if problem is None:
                break
            if final:
                return OwnerInputOutcome('uncertain', 'paste_unverified', {'paste_check': problem, 'paste_checks': attempt})
            self.sleep(PASTE_VERIFY_INTERVAL)
        for attempt in (1, 2):
            receipt = {'submit_attempts': attempt}
            if broker.tmux('send-keys', '-t', snap['pane_id'], 'Enter')[0]:
                return OwnerInputOutcome('uncertain', 'submit_failed', receipt)
            self.sleep(self.submit_settle)
            try:
                _, seen, after = look()
            except OwnerInputDeferred:
                break
            if seen != snap:
                return OwnerInputOutcome('uncertain', 'session_changed', receipt)
            unsent = after.state == 'pasted'
            if unsent and attempt == 2 or after.state == 'text' and after.reason == 'composer_not_empty':
                return OwnerInputOutcome('uncertain', 'submit_unconfirmed', receipt)
            if not unsent:
                break
        return OwnerInputOutcome('submitted', 'processing_not_confirmed', receipt)

    @staticmethod
    def _paste(broker, pane, text, workdir):
        """Through a private file, so the text is in no argument list. None when done, else the outcome."""
        path, buffer = Path(workdir) / f'paste-{uuid4().hex}.paste', f'qorqut-owner-{uuid4().hex}'
        try:
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | _private_files.close_on_exec_flag()
            descriptor = _private_files.open_entry(path.parent, path.name, flags, mode=0o600)
            try:
                os.write(descriptor, text.encode('utf-8'))
            finally:
                os.close(descriptor)
            if broker.tmux('load-buffer', '-b', buffer, str(path))[0]:
                return OwnerInputOutcome('deferred', 'paste_failed')
            if broker.tmux('paste-buffer', '-d', '-r', '-p', '-b', buffer, '-t', pane)[0]:
                return OwnerInputOutcome('uncertain', 'paste_failed')
            return None
        except OSError:
            return OwnerInputOutcome('deferred', 'paste_failed')
        finally:
            try:
                with open(path, 'r+b') as handle:
                    handle.write(bytes(path.stat().st_size))
                    handle.flush()
                    os.fsync(handle.fileno())
            except OSError:
                pass
            path.unlink(missing_ok=True)
            broker.tmux('delete-buffer', '-b', buffer)
