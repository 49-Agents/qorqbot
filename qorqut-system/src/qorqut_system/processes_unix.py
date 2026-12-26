"""Local process observations and process-group control on Linux and macOS; unavailable evidence raises OSError.

Linux keeps its existing kernel start-tick identities. macOS uses the kernel boot
UUID and psutil's creation time in integer microseconds. Neither a process name
nor an open file substitutes for a verified process lifetime or a held lock.

A process started here leads its own session, so stopping it reaches every process it started.
"""
from collections import namedtuple
from contextlib import suppress
from functools import lru_cache
import json
import os
from pathlib import Path
import plistlib
import selectors
import signal
import socket
import subprocess
import sys
import time
import uuid

from .errors import PipeExchange

# Claude Code runs as .../claude/versions/<version>, and macOS names the process after that file.
CLAUDE_VERSIONED = '/claude/versions/'


def darwin():
    return sys.platform == 'darwin'


def _psutil():
    import psutil
    return psutil


def _terminal(process):
    """psutil caches its map of terminals, so a terminal opened later is found only once the map is rebuilt."""
    tty = process.terminal()
    if tty is None:
        try:
            from psutil import _psposix
            _psposix.get_terminal_map.cache_clear()
        except (ImportError, AttributeError):
            return None
        tty = process.terminal()
    return tty


def _read(pid, operation):
    psutil = _psutil()
    try:
        process = psutil.Process(int(pid))
        born = process.create_time()
        result = operation(process)
        if psutil.Process(int(pid)).create_time() != born:
            raise ProcessLookupError('Process identity changed during inspection')
        return result
    except (psutil.NoSuchProcess, psutil.ZombieProcess) as exc:
        raise ProcessLookupError(int(pid)) from exc
    except psutil.AccessDenied as exc:
        raise PermissionError('Cannot inspect process ' + str(pid)) from exc


def _tty_group(process, pid):
    tty = _terminal(process)
    foreground, device = -1, 0
    if tty:
        descriptor = os.open(tty, os.O_RDONLY | os.O_NONBLOCK | os.O_NOCTTY)
        try:
            try:
                foreground = os.tcgetpgrp(descriptor)
            except OSError:
                # tcgetpgrp may be refused for another session's terminal; ps needs no terminal of its own.
                try:
                    output = subprocess.check_output(['/bin/ps', '-o', 'tpgid=', '-p', str(int(pid))], text=True, timeout=2)
                    foreground = int(output.strip())
                except (subprocess.SubprocessError, ValueError) as exc:
                    raise OSError('Cannot inspect terminal foreground process group') from exc
            device = os.fstat(descriptor).st_rdev
        finally:
            os.close(descriptor)
    return device, foreground


def _proc(pid, entry):
    return Path(f'/proc/{int(pid)}/{entry}')


def _ended(process):
    return process.status() in {_psutil().STATUS_ZOMBIE, _psutil().STATUS_DEAD}


def _born(process):
    return str(round(process.create_time() * 1_000_000))


def fields(pid, terminal=False):
    """The fields of ``/proc/<pid>/stat`` from the state on, so the start time is field 19.

    macOS fills in 0 to 5 and 19 only, and 4 and 5 (terminal and foreground group) only for ``terminal``, which opens
    the terminal's device."""
    if not darwin():
        return fields_as_given(int(pid))

    def observe(process):
        device, foreground = _tty_group(process, pid) if terminal else (0, -1)
        shown = ('Z' if _ended(process) else 'S', process.ppid(), os.getpgid(int(pid)), os.getsid(int(pid)),
                 device, foreground)
        return [*map(str, shown), *['0'] * 13, _born(process)]
    return _read(pid, observe)


def fields_as_given(pid):
    """``pid`` goes into the path as it is, so ``self`` works on Linux."""
    if darwin():
        return fields(pid)
    return Path(f'/proc/{pid}/stat').read_text().rsplit(')', 1)[1].split()


def start_token(pid):
    return _read(pid, _born) if darwin() else fields(pid)[19]


def is_zombie(pid):
    return _read(pid, _ended) if darwin() else fields(pid)[0] in {'Z', 'X'}


def is_zombie_as_given(pid):
    return is_zombie(pid) if darwin() else fields_as_given(pid)[0] in {'Z', 'X'}


def pid_identity(pid):
    if is_zombie(pid):
        raise ProcessLookupError(int(pid))
    return f'{int(pid)}:{start_token(pid)}'


@lru_cache(maxsize=1)
def _darwin_boot_id():
    try:
        value = subprocess.check_output(['/usr/sbin/sysctl', '-n', 'kern.bootsessionuuid'], text=True, timeout=3).strip()
        return str(uuid.UUID(value))
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        raise OSError('Cannot establish the kernel boot identity') from exc


@lru_cache(maxsize=1)
def _darwin_machine_id():
    try:
        raw = subprocess.check_output(['/usr/sbin/ioreg', '-a', '-rd1', '-c', 'IOPlatformExpertDevice'], timeout=3)
        return str(uuid.UUID(plistlib.loads(raw)[0]['IOPlatformUUID']))
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, IndexError, TypeError, plistlib.InvalidFileException) as exc:
        raise OSError('Cannot establish the host platform identity') from exc


def boot_id_plain():
    return _darwin_boot_id() if darwin() else Path('/proc/sys/kernel/random/boot_id').read_text().strip()


def boot_id():
    try:
        return boot_id_plain()
    except OSError as error:
        raise OSError('Cannot establish the kernel boot identity') from error


def machine_id():
    return _darwin_machine_id() if darwin() else Path('/etc/machine-id').read_text().strip()


def identity(pid):
    return boot_id() + ':' + start_token(pid)


def namespace_id(pid=None):
    if darwin():
        return 'darwin:' + boot_id()
    return os.readlink(_proc(os.getpid() if pid is None else pid, 'ns/pid'))


def _numbers():
    return [entry.name for entry in Path('/proc').iterdir() if entry.name.isdecimal()]


def pids():
    return _psutil().pids() if darwin() else [*map(int, _numbers())]


def _status(pid, label):
    lines = _proc(pid, 'status').read_text().splitlines()
    return next((line.split() for line in lines if line.startswith(label)), None)


def namespace_pids():
    """``{(namespace, pid inside it): pid here}``, all of them texts."""
    found = {}
    for number in [] if darwin() else _numbers():
        with suppress(OSError):
            namespace, inner = namespace_id(number), _status(number, 'NSpid:')
            if inner:
                found[namespace, inner[-1]] = number
    return found


def uids(pid):
    """Real, effective and saved."""
    if darwin():
        return tuple(_read(pid, lambda p: p.uids()))
    owner = _status(pid, 'Uid:')
    if owner is None:
        raise OSError('Cannot establish process ownership')
    return tuple(map(int, owner[1:4]))


def cmdline(pid):
    if darwin():
        return _read(pid, lambda p: p.cmdline())
    return [word for word in _proc(pid, 'cmdline').read_bytes().decode('utf-8', 'replace').split('\0') if word]


def cmdline_contains(pid, needle):
    return needle in cmdline(pid) if darwin() else needle.encode() in _proc(pid, 'cmdline').read_bytes()


def cmdline_parts(pid):
    return cmdline(pid) if darwin() else _proc(pid, 'cmdline').read_bytes().decode().split('\0')


def _darwin_name(process):
    value = process.name()
    try:
        executable = process.exe()
    except _psutil().AccessDenied:
        return value
    return 'claude' if CLAUDE_VERSIONED in executable and Path(executable).name == value else value


def name(pid):
    return _read(pid, _darwin_name) if darwin() else _proc(pid, 'comm').read_text().strip()


def exe(pid):
    path = _read(pid, lambda p: p.exe()) if darwin() else os.readlink(_proc(pid, 'exe'))
    return Path(path.removesuffix(' (deleted)'))


def cwd(pid):
    return Path(_read(pid, lambda p: p.cwd()) if darwin() else os.readlink(_proc(pid, 'cwd')))


def _environment(pid, errors):
    if not darwin():
        entries = _proc(pid, 'environ').read_bytes().decode('utf-8', errors).split('\0')
        return dict(entry.split('=', 1) for entry in entries if '=' in entry)
    found = _read(pid, lambda p: p.environ())
    # macOS hides a restricted process's environment as {}, which proves nothing about a marker.
    if not found and int(pid) != os.getpid():
        raise PermissionError('macOS did not expose the process environment')
    return found


def environ(pid):
    return _environment(pid, 'replace')


def environ_strict(pid):
    return _environment(pid, 'strict')


def user_id():
    return os.getuid()


def effective_user_id():
    return os.geteuid()


def parent_pid(pid):
    return _read(pid, lambda p: p.ppid()) if darwin() else int(fields(pid)[1])


def process_group(pid):
    return os.getpgid(int(pid)) if darwin() else int(fields(pid)[2])


def foreground_group(pid):
    """-1 for a process without a terminal."""
    return int(fields(pid, terminal=True)[5])


def session_id(pid):
    return os.getsid(int(pid))


class OpenFile(namedtuple('OpenFile', 'name path device inode')):
    pass


def _open_descriptors(pid, read):
    found = []
    for entry in [] if darwin() else _proc(pid, 'fd').iterdir():
        with suppress(OSError):
            found.append(read(entry))
    return found


def open_links(pid):
    return _open_descriptors(pid, os.readlink)


def open_files(pid):
    def read(entry):
        path, info = entry.readlink(), entry.stat()
        return OpenFile(entry.name, path, info.st_dev, info.st_ino)
    return _open_descriptors(pid, read)


def open_flags(pid, name):
    """The flags ``pid`` opened its file ``name`` with; ``OSError`` when they cannot be read, as always on macOS."""
    if darwin():
        raise OSError('macOS does not show how another process opened a file')
    for line in _proc(pid, f'fdinfo/{name}').read_text().splitlines():
        if line.startswith('flags:'):
            return int(line.split()[1], 8)
    raise OSError('Cannot establish how the process opened the file')


def owns_listener(pid, port, address=None):
    if darwin():
        def inspect(process):
            for connection in process.net_connections(kind='inet'):
                if connection.status != _psutil().CONN_LISTEN or not connection.laddr:
                    continue
                host, number = connection.laddr[:2]
                if number == port and (address is None or host == address):
                    return True
            return False
        return _read(pid, inspect)
    # The kernel writes an IPv4 address as the hexadecimal digits of its reversed bytes.
    wanted = None if address is None else socket.inet_aton(address)[::-1].hex().upper()
    held = set()
    for entry in _proc(pid, 'fd').iterdir():
        with suppress(FileNotFoundError):
            held.add(os.readlink(entry))
    for table in ('net/tcp', 'net/tcp6'):
        for row in map(str.split, _proc(pid, table).read_text().splitlines()[1:]):
            host, _, number = row[1].rpartition(':')
            if (row[3] == '0A' and int(number, 16) == port and wanted in (None, host)
                    and f'socket:[{row[9]}]' in held):
                return True
    return False


def _darwin_signals(pid, root):
    """An unreadable sign counts as absent: macOS hides them for its own programs."""
    try:
        if exe(pid).is_relative_to(root):
            return True
    except PermissionError:
        pass
    try:
        return environ(pid).get('QORQUT_FOLDER_ROOT') == str(root)
    except PermissionError:
        return False


def owned(root, *, exclude=()):
    root = Path(root).resolve()
    excluded = {os.getpid(), *map(int, exclude)}
    seen = {}
    for pid in pids():
        if pid <= 0 or pid in excluded:
            continue
        try:
            if os.geteuid() not in uids(pid) or is_zombie(pid):
                continue
            born, parent = identity(pid), None
            if darwin():
                belongs, parent = _darwin_signals(pid, root), parent_pid(pid)
            else:
                belongs = exe(pid).is_relative_to(root) or environ(pid).get('QORQUT_FOLDER_ROOT') == str(root)
            if identity(pid) != born:
                raise OSError('Process identity changed during ownership inspection')
        except (ProcessLookupError, FileNotFoundError):
            continue
        except PermissionError:
            if darwin():
                continue
            raise
        seen[pid] = born, belongs, parent
    found = []
    for pid, (born, belongs, parent) in seen.items():
        # Only macOS has parents here: its own programs hide both signs, so an owned ancestor counts for them.
        passed = {pid}
        while not belongs and parent in seen and parent not in passed:
            passed.add(parent)
            _, belongs, parent = seen[parent]
        if belongs:
            found.append({'pid': pid, 'identity': born})
    return found


def register_after_fork(callback):
    os.register_at_fork(after_in_child=callback)


def start_in_background(argv, **options):
    """``subprocess.Popen`` in a session of its own, which already gives what ``outlive_caller`` asks for."""
    options.pop('outlive_caller', None)
    return subprocess.Popen(argv, **{**options, 'start_new_session': True})


_OUT_OF_TIME = 'timeout', 'the program conversation ran out of time'


class Conversation:
    """The deadline covers the whole conversation, and ``output_bound`` counts the unread bytes of each stream."""

    def __init__(self, command, *, env=None, timeout=30, output_bound=65536):
        pipe = subprocess.PIPE
        self._process = subprocess.Popen(command, stdin=pipe, stdout=pipe, stderr=pipe, env=env, bufsize=0)
        self._deadline = time.monotonic() + timeout
        self._bound = output_bound
        self._output, self._errors = bytearray(), bytearray()
        self._selector = selectors.DefaultSelector()
        self._closed = False
        try:
            os.set_blocking(self._process.stdin.fileno(), False)
            for stream, unread in ((self._process.stdout, self._output), (self._process.stderr, self._errors)):
                os.set_blocking(stream.fileno(), False)
                self._selector.register(stream, selectors.EVENT_READ, unread)
        except BaseException:
            self.close()
            raise

    def _left(self):
        return self._deadline - time.monotonic()

    def _drain(self):
        left = self._left()
        ready = self._selector.select(left) if left > 0 else None
        if not ready:
            raise PipeExchange(*_OUT_OF_TIME)
        for key, _ in ready:
            if key.data is None:        # the program's input, which is only waited for
                continue
            chunk = os.read(key.fd, 65536)
            if not chunk:
                self._selector.unregister(key.fileobj)
                continue
            key.data.extend(chunk)
            if len(key.data) > self._bound:
                raise PipeExchange('bound', 'the program output passed its bound')

    def send(self, data):
        rest = memoryview(data)
        while rest:
            if self._left() <= 0:
                raise PipeExchange(*_OUT_OF_TIME)
            try:
                rest = rest[os.write(self._process.stdin.fileno(), rest):]
            except BlockingIOError:
                self._selector.register(self._process.stdin, selectors.EVENT_WRITE, None)
                try:
                    self._drain()
                finally:
                    self._selector.unregister(self._process.stdin)

    def expect(self, line):
        """``line`` comes without its newline."""
        while b'\n' not in self._output:
            if self._selector.get_map():
                self._drain()
                continue
            # The pipes close a moment before the exit can be seen.
            try:
                self._process.wait(timeout=max(0, self._left()))
            except subprocess.TimeoutExpired:
                raise PipeExchange(*_OUT_OF_TIME) from None
            raise PipeExchange('ended', 'the program ended before its acknowledgement')
        found, _, self._output[:] = self._output.partition(b'\n')
        if found != line:
            raise PipeExchange('acknowledgement', 'the program answered something else')

    def abort(self, data):
        if self._process.poll() is None:
            with suppress(OSError):
                os.write(self._process.stdin.fileno(), data)

    def finish(self):
        self._process.stdin.close()
        while self._selector.get_map():
            self._drain()
        if self._process.wait(timeout=max(0.01, self._left())) != 0 or self._output or self._errors:
            raise PipeExchange('dirty', 'the program did not finish cleanly')

    def close(self):
        """A running program gets one second after the end of its input, to clean up, before it is killed."""
        if self._closed:
            return
        self._closed = True
        self._selector.close()
        process = self._process
        if process.poll() is None:
            with suppress(OSError):
                process.stdin.close()
            try:
                process.wait(timeout=1)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        for stream in (process.stdin, process.stdout, process.stderr):
            with suppress(OSError, ValueError):
                stream.close()

    def __enter__(self):
        return self

    def __exit__(self, *_exception):
        self.close()


def converse(command, *, env=None, timeout=30, output_bound=65536):
    return Conversation(command, env=env, timeout=timeout, output_bound=output_bound)


class OutputWaiter:
    def __init__(self, stream):
        self._selector = selectors.DefaultSelector()
        try:
            self._selector.register(stream, selectors.EVENT_READ)
        except BaseException:
            self.close()
            raise

    def wait(self, timeout):
        return bool(self._selector.select(timeout))

    def close(self):
        self._selector.close()


def output_waiter(stream):
    return OutputWaiter(stream)


def _start_ticks(pid):
    # Read as bytes: a command name need not be UTF-8.
    with open(f'/proc/{pid}/stat', 'rb') as stream:
        return stream.read().rsplit(b')', 1)[1].split()[19].decode()


def process_token():
    start = ''
    if darwin():
        start = _read(os.getpid(), lambda process: str(int(process.create_time() * 1_000_000)))
    else:
        with suppress(OSError, IndexError):
            start = _start_ticks('self')
    return f'{socket.gethostname()}:{os.getpid()}:{start}'


def token_alive(token):
    """False only when the process is known to be gone; a token that says too little counts as alive."""
    if not token or (not darwin() and not os.path.isdir('/proc/self')):
        return True
    try:
        host, number, start = token.rsplit(':', 2)
        pid = int(number)
    except ValueError:
        return True
    if host != socket.gethostname():
        return True
    if darwin():
        psutil = _psutil()
        try:
            current = str(int(psutil.Process(pid).create_time() * 1_000_000))
        except psutil.NoSuchProcess:
            return False
        except psutil.AccessDenied:
            return True
    else:
        try:
            current = _start_ticks(pid)
        except (OSError, IndexError):
            return False
    return not start or current == start


def _signal_process(process, number, group):
    with suppress(OSError):
        if group and os.getpgid(process.pid) == process.pid:
            os.killpg(process.pid, number)
        elif number == signal.SIGKILL:
            process.kill()
        else:
            process.terminate()


def terminate_process(process, *, group=True):
    _signal_process(process, signal.SIGTERM, group)


def kill_process(process, *, group=True):
    _signal_process(process, signal.SIGKILL, group)


def ask_to_reload(process):
    if process.poll() is not None:
        return False
    try:
        process.send_signal(signal.SIGHUP)
    except OSError:
        return False
    return True


def ignore_hangup():
    signal.signal(signal.SIGHUP, signal.SIG_IGN)


def _signal_group(pid, number):
    """macOS refuses the signal for a group whose processes have all ended and only wait to be collected; Linux accepts it."""
    try:
        os.killpg(pid, number)
    except PermissionError:
        if not darwin() or not _has_ended(pid):
            raise


def _has_ended(pid):
    try:
        return is_zombie(pid)
    except ProcessLookupError:
        return True


def terminate_pid(pid):
    os.kill(pid, signal.SIGTERM)


def kill_pid(pid):
    os.kill(pid, signal.SIGKILL)


def terminate_process_group(pid):
    _signal_group(pid, signal.SIGTERM)


def kill_process_group(pid):
    _signal_group(pid, signal.SIGKILL)


def wait_for_exit_without_reaping(pid):
    """The zombie keeps its pid from being reused; False when this system cannot wait that way."""
    pid = int(pid)
    if hasattr(os, 'waitid'):
        try:
            os.waitid(os.P_PID, pid, os.WEXITED | os.WNOWAIT)
        except OSError:
            return False
        return True
    try:
        import select
        queue = select.kqueue()
        try:
            event = select.kevent(pid, select.KQ_FILTER_PROC, select.KQ_EV_ADD | select.KQ_EV_ONESHOT, select.KQ_NOTE_EXIT)
            queue.control([event], 1, None)
            return True
        finally:
            queue.close()
    except (AttributeError, OSError, ValueError):
        return False


def stop_process_group(process, *, grace=2.0, even_when_ended=False):
    """``process`` leads its own group; ``grace`` is the wait in seconds after each of the two signals."""
    if process.poll() is not None and not even_when_ended:
        return
    for number in (signal.SIGTERM, signal.SIGKILL):
        with suppress(ProcessLookupError):
            _signal_group(process.pid, number)
        with suppress(OSError, subprocess.TimeoutExpired):
            process.wait(timeout=grace)
            return


def _identified_alive(pid, expected_identity):
    try:
        return identity(pid) == expected_identity and not is_zombie(pid)
    except (OSError, ValueError, IndexError, TypeError):
        return False


def stop_identified_process(pid, expected_identity, *, term_wait=3.0, kill_wait=2.0) -> bool:
    """True when that very process was running and is gone."""
    if (not isinstance(pid, int) or isinstance(pid, bool) or pid <= 1 or not expected_identity
            or not _identified_alive(pid, expected_identity)):
        return False
    for number, wait in ((signal.SIGTERM, term_wait), (signal.SIGKILL, kill_wait)):
        # Checked again before each signal: the pid may belong to another process by now.
        if not _identified_alive(pid, expected_identity):
            return True
        try:
            if os.getpgid(pid) == pid != os.getpgrp():
                os.killpg(pid, number)
            else:
                os.kill(pid, number)
        except OSError:
            break
        deadline = time.monotonic() + wait
        while time.monotonic() < deadline:
            if not _identified_alive(pid, expected_identity):
                return True
            time.sleep(0.05)
    return not _identified_alive(pid, expected_identity)


def main(argv=None):
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    commands.add_parser('identity').add_argument('pid', type=int)
    listing = commands.add_parser('owned')
    listing.add_argument('root')
    listing.add_argument('--exclude-pid', type=int, action='append', default=[])
    options = parser.parse_args(argv)
    single = options.command == 'identity'
    try:
        if single and is_zombie(options.pid):
            return 3
        print(identity(options.pid) if single else json.dumps(owned(options.root, exclude=options.exclude_pid)))
        return 0
    except (ProcessLookupError, FileNotFoundError):
        return 3 if single else 1
    except (OSError, ValueError, IndexError) as error:
        print('Process inspection unavailable: ' + type(error).__name__, file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
