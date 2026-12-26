#!/usr/bin/env python3
"""The ./qorqbot command, shipped alone as runtime/launch.py: standard library only, run by the system Python.

Installed updaters of other versions load it and call its functions, so names and signatures stay.
"""
import argparse
import base64
import errno
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shlex
import signal
import shutil
import socket
import subprocess
import sys
import tarfile
import time
import urllib.request
import uuid
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None


def read_json(path):
    return json.loads(path.read_text())


def save_json(path, value):
    temp = path.with_suffix('.new')
    with temp.open('w') as stream:
        json.dump(value, stream, indent=2)
        stream.write('\n')
        stream.flush()
        os.fsync(stream.fileno())
    temp.replace(path)
    descriptor = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def link_user_keychains(home, user_home):
    """Link only Library/Keychains into the private home: agent CLIs sign in through the macOS login keychain."""
    target = Path(user_home) / 'Library/Keychains'
    link = Path(home) / 'Library/Keychains'
    if Path(home).resolve() == Path(user_home).resolve() or not target.is_dir() or link.is_symlink() or link.exists():
        return
    link.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    link.symlink_to(target, target_is_directory=True)


OWN_CLIENT_HOMES = 'instance/config/own-client-homes'


def own_client_homes(root):
    """Installations initialized before this record existed keep using the user's own agent client folders."""
    return (root / OWN_CLIENT_HOMES).is_file()


def environment(root, home):
    runtime = root / 'runtime'
    env = dict(os.environ)
    user_home = Path(env.get('HOME', str(Path.home())))
    user_path = env.get('PATH', os.defpath)
    # The invoking user's own settings; None records "unset".
    native_env = {key: env.get(key) for key in (
        'HOME', 'PATH', 'CLAUDE_CONFIG_DIR', 'CODEX_HOME', 'XDG_CONFIG_HOME', 'XDG_CACHE_HOME', 'XDG_DATA_HOME',
        'XDG_STATE_HOME', 'XDG_RUNTIME_DIR', 'TMPDIR', 'npm_config_cache', 'PIP_CACHE_DIR', 'GIT_CONFIG_NOSYSTEM',
        'GIT_CONFIG_GLOBAL', 'PIP_CONFIG_FILE', 'PIP_NO_INDEX')}
    native_env.update(HOME=str(user_home), PATH=user_path)
    own, client_homes = own_client_homes(root), {}
    for variable, folder, default in (('CLAUDE_CONFIG_DIR', 'instance/home/claude', '.claude'),
                                      ('CODEX_HOME', 'instance/home/codex', '.codex')):
        if env.get(variable):
            client_homes[variable] = env[variable]
        elif own:
            (root / folder).mkdir(parents=True, exist_ok=True, mode=0o700)
            client_homes[variable] = native_env[variable] = str(root / folder)
        else:
            # Not recorded in native_env: naming the default folder would make Claude Code read another sign-in.
            client_homes[variable] = str(user_home / default)
    env['QORQUT_NATIVE_USER_ENV'] = json.dumps(native_env)
    # QORQUT_TELEGRAM_CONFIG_FILE is deliberately kept: migrate_telegram's carry-over reads it.
    for key in ('PYTHONHOME', 'PYTHONPATH', 'VIRTUAL_ENV', 'QORQUT_INSTALLATION_CONFIG', 'QORQUT_APP_MANIFEST',
                'QORQUT_DASH_TOKEN', 'QORQUT_MCP_URL', 'BAZARLYK_MCP_URL', 'QORQUT_TERMINAL_WORKSPACE', 'PIP_TARGET',
                'PIP_PREFIX', 'PIP_ROOT', 'PIP_USER', 'PYTHONUSERBASE', 'QORQUT_NATIVE_ROOT', 'QORQBOT_IN_APP_UPDATE'):
        env.pop(key, None)
    for key, path in {'HOME': home, 'XDG_CONFIG_HOME': home / 'config', 'XDG_CACHE_HOME': home / 'cache',
                      'XDG_DATA_HOME': home / 'data', 'XDG_STATE_HOME': home / 'state',
                      'XDG_RUNTIME_DIR': home / 'run', 'TMPDIR': home / 'tmp',
                      'npm_config_cache': home / 'cache/npm', 'PIP_CACHE_DIR': home / 'cache/pip'}.items():
        path.mkdir(parents=True, exist_ok=True, mode=0o700)
        env[key] = str(path)
    if sys.platform == 'darwin':
        link_user_keychains(home, user_home)
    shipped = [str(runtime / 'native/bin')] if (runtime / 'native/bin').is_dir() else []
    env.update({
        'PATH': os.pathsep.join([str(runtime / 'venv/bin'), *shipped, user_path]),
        'QORQUT_FOLDER_ROOT': str(root),
        'QORQUT_CALENDAR_CONFIG': str(root / 'instance/config/calendar.json'),
        'QORQUT_DASH_HOST': '127.0.0.1',
        'TMUX_TMPDIR': str(root / '.run'),
        'GIT_CONFIG_NOSYSTEM': '1', 'GIT_CONFIG_GLOBAL': os.devnull,
        'PYTHONDONTWRITEBYTECODE': '1', 'PIP_DISABLE_PIP_VERSION_CHECK': '1',
        'PIP_CONFIG_FILE': os.devnull, 'PIP_NO_INDEX': '1',
        'LANG': 'C.UTF-8',
        **client_homes,
    })
    browser_tool = shipped_agent_browser(root) or agent_browser_path(root)
    if 'QORQUT_AGENT_BROWSER_EXECUTABLE' not in env and browser_tool.is_file():
        env['QORQUT_AGENT_BROWSER_EXECUTABLE'] = str(browser_tool)
    timezone_file = root / 'instance/config/operational-timezone'
    if timezone_file.exists():
        zone = timezone_file.read_text().strip()
    else:
        zone = (env.get('QORQUT_TIMEZONE', '')
                or str(Path('/etc/localtime').resolve()).partition('/zoneinfo/')[2] or 'UTC')
    try:
        ZoneInfo(zone)
    except (ValueError, ZoneInfoNotFoundError):
        raise RuntimeError('The installation timezone is not a valid IANA timezone: ' + zone) from None
    env['QORQUT_TIMEZONE'] = zone
    return env


BUNDLED_TREES = ('native', 'venv')


def _sha256(path):
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest()


def tree_digest(folder):
    """One SHA-256 over every file (path, owner-executable bit, content) and link (path, target); part of the manifest."""
    entries = []
    for base, directories, files in os.walk(folder):
        for name in directories + files:
            path = Path(base) / name
            relative = path.relative_to(folder).as_posix()
            if path.is_symlink():
                entries.append((relative, 'link', os.readlink(path)))
            elif path.is_file():
                digest = _sha256(path)
                entries.append((relative, 'program' if path.stat().st_mode & 0o100 else 'file', digest))
            elif not path.is_dir():
                raise RuntimeError('Unexpected special file in the package: ' + relative)
    return hashlib.sha256(b''.join('\0'.join(entry).encode() + b'\n' for entry in sorted(entries))).hexdigest()


def bundled(runtime):
    """{folder: digest} of what a self-contained package ships ready to use; empty for other packages."""
    trees = read_json(runtime / 'PAYLOAD.json').get('bundled') or {}
    if not isinstance(trees, dict) or set(trees) - set(BUNDLED_TREES):
        raise RuntimeError('Unsupported package manifest')
    return trees


def verify(runtime):
    manifest = read_json(runtime / 'PAYLOAD.json')
    if manifest.get('format') != 1:
        raise RuntimeError('Unsupported package manifest')
    for name, expected in bundled(runtime).items():
        # Extensions get installed into a venv in use, so it is checked only as shipped.
        if name == 'venv' and (runtime / 'ENVIRONMENT.json').exists():
            continue
        if not (runtime / name).is_dir() or tree_digest(runtime / name) != expected:
            raise RuntimeError('Package checksum failed: ' + name)
    for name, expected in manifest['files'].items():
        if Path(name).is_absolute() or '..' in Path(name).parts:
            raise RuntimeError('Invalid package path')
        path = runtime / name
        if not path.is_file() or not path.resolve().is_relative_to(runtime):
            raise RuntimeError('Missing package file: ' + name)
        if _sha256(path) != expected:
            raise RuntimeError('Package checksum failed: ' + name)
    return manifest


def run(argv, *, env, cwd, log=None):
    """With `log`, output is appended there and a failure raises with its last lines."""
    argv = list(map(str, argv))
    if log is None:
        subprocess.run(argv, env=env, cwd=cwd, check=True)
        return
    path = Path(log)
    with path.open('ab') as stream:
        stream.write(('\n$ ' + shlex.join(argv) + '\n').encode())
        stream.flush()
        start = stream.tell()
        code = subprocess.run(argv, env=env, cwd=cwd, stdout=stream, stderr=subprocess.STDOUT).returncode
    if code:
        with path.open('rb') as stream:
            stream.seek(max(start, path.stat().st_size - 8192))
            lines = [line for line in stream.read().decode(errors='replace').splitlines() if line.strip()][-5:]
        raise RuntimeError('Setting up Qorqbot did not finish:\n  ' + '\n  '.join(lines or ['no details'])
                           + '\nThe full details are in ' + str(log))


INITIALIZATION_RECEIPT = 'instance/config/initialization-receipt.json'


def setup_log(root):
    """The instance folder must stay empty until initialized, so until then the log waits in .run."""
    root = Path(root)
    if not (root / INITIALIZATION_RECEIPT).exists():
        (root / '.run').mkdir(mode=0o700, exist_ok=True)
        return root / '.run/setup.log'
    logs = root / 'instance/logs'
    logs.mkdir(mode=0o700, exist_ok=True)
    return logs / 'setup.log'


def keep_setup_log(root):
    waiting = Path(root) / '.run/setup.log'
    if waiting.is_file():
        with setup_log(root).open('ab') as stream:
            stream.write(waiting.read_bytes())
        waiting.unlink()


def install_hint(*packages, system=None):
    if (system or platform.system()) == 'Darwin':
        # Homebrew's python@3.12 includes venv support.
        names = {'python3.12': 'python@3.12', 'python3.12-venv': 'python@3.12'}
        return 'brew install ' + ' '.join(dict.fromkeys(names.get(p, p) for p in packages))
    return 'sudo apt install ' + ' '.join(dict.fromkeys(packages))


def require_prerequisites(env, self_contained=False, system=None):
    if self_contained:
        if sys.version_info[:2] != (3, 12):
            raise RuntimeError('Start Qorqbot with its own ./qorqbot command, which uses the Python shipped in this folder.')
        return
    names, packages = [], []
    if sys.version_info[:2] != (3, 12):
        names.append('Python 3.12 with venv support')
        packages += ['python3.12', 'python3.12-venv']
    else:
        try:
            import ensurepip  # noqa: F401
        except ImportError:
            names.append('Python 3.12 venv support')
            packages.append('python3.12-venv')
    if not shutil.which('git', path=env.get('PATH')):
        names.append('Git')
        packages.append('git')
    if names:
        one = len(names) == 1
        listed = names[0] if one else ', '.join(names[:-1]) + ' and ' + names[-1]
        raise RuntimeError(f"{listed} {'is' if one else 'are'} required. Install "
                           f"{'it' if one else 'them'} with this command, then run ./qorqbot again:\n  "
                           + install_hint(*packages, system=system))


# Keep equal to app/tools/browser/package-lock.json.
AGENT_BROWSER_VERSION = '0.38.1'
AGENT_BROWSER_URL = 'https://registry.npmjs.org/agent-browser/-/agent-browser-0.38.1.tgz'
AGENT_BROWSER_SHA512 = 'k58FCz0yUOCANoNkMiqJe+H2y6r6sUZazqXsWF+MYq1iRC42PjtLcBoag6SSTOD/FRQppvPDvE5HDYEhclvnhw=='
AGENT_BROWSER_LIMIT = 200 * 1024 * 1024
CHROME_URL = 'https://www.google.com/chrome/'


def agent_browser_binary_name(system=None, machine=None):
    system, machine = (system or platform.system()), (machine or platform.machine()).lower()
    chip = {'arm64': 'arm64', 'aarch64': 'arm64', 'x86_64': 'x64', 'amd64': 'x64'}.get(machine)
    if system == 'Darwin' and chip:
        return 'agent-browser-darwin-' + chip
    if system == 'Linux' and chip == 'x64':
        return 'agent-browser-linux-x64'
    return None


def agent_browser_path(root):
    return Path(root) / 'tools' / ('agent-browser-' + AGENT_BROWSER_VERSION) / 'agent-browser'


def _is_program(path):
    return path.is_file() and os.access(path, os.X_OK)


def shipped_agent_browser(root):
    for place in ('runtime/native/bin/agent-browser', 'runtime/tools/agent-browser'):
        path = Path(root) / place
        if _is_program(path):
            return path
    return None


def _download(url, destination, limit, timeout=120, opener=urllib.request.urlopen):
    """Returns the base64 SHA-512 of what was written."""
    digest = hashlib.sha512()
    size = 0
    with opener(url, timeout=timeout) as response, destination.open('wb') as output:
        while chunk := response.read(1024 * 1024):
            size += len(chunk)
            if size > limit:
                raise RuntimeError('The agent-browser download is larger than expected')
            digest.update(chunk)
            output.write(chunk)
    return base64.b64encode(digest.digest()).decode()


def extract_agent_browser(archive, name, target):
    with tarfile.open(archive, 'r:gz') as package:
        member = package.getmember('package/bin/' + name)
        if not member.isfile():
            raise RuntimeError('The agent-browser package has an unexpected layout')
        with package.extractfile(member) as source, Path(target).open('wb') as output:
            shutil.copyfileobj(source, output)
    Path(target).chmod(0o755)


def ensure_agent_browser(root, *, system=None, machine=None, download=_download):
    """(path, None), or (None, reason) when offline or unsupported; a bad download raises."""
    shipped = shipped_agent_browser(root)
    if shipped is not None:
        return shipped, None
    target = agent_browser_path(root)
    if _is_program(target):
        return target, None
    name = agent_browser_binary_name(system, machine)
    if name is None:
        return None, 'Web browsing for agents is not available on this machine type.'
    work = target.parent.parent / ('.agent-browser-download-' + str(os.getpid()))
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True, mode=0o700)
    try:
        archive = work / 'package.tgz'
        try:
            integrity = download(AGENT_BROWSER_URL, archive, AGENT_BROWSER_LIMIT)
        except OSError:
            return None, 'Could not download the browser tool for agents. Qorqbot tries again at the next start.'
        if integrity != AGENT_BROWSER_SHA512:
            raise RuntimeError('The agent-browser download does not match its pinned checksum')
        staged = work / 'agent-browser'
        extract_agent_browser(archive, name, staged)
        check = subprocess.run([str(staged), '--version'], capture_output=True, text=True, timeout=30,
                               stdin=subprocess.DEVNULL)
        if check.returncode != 0 or AGENT_BROWSER_VERSION not in check.stdout:
            raise RuntimeError('The downloaded agent-browser does not run on this machine')
        target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.replace(staged, target)
        return target, None
    finally:
        shutil.rmtree(work, ignore_errors=True)


# Keep equal to app/qorqut/agent_cli_install.py, which downloads these.
AGENT_CLI_VERSIONS = {'claude': '2.1.327', 'codex': '0.170.0'}
AGENT_CLI_EXECUTABLE = {'claude': 'QORQUT_CLAUDE_EXECUTABLE', 'codex': 'QORQUT_CODEX_EXECUTABLE'}
AGENT_CLI_ENTRY = {'claude': 'claude', 'codex': 'bin/codex'}


def agent_cli_path(root, provider):
    return Path(root) / 'tools' / f'{provider}-{AGENT_CLI_VERSIONS[provider]}' / AGENT_CLI_ENTRY[provider]


def chrome_installed(path=None, system=None):
    """Google Chrome only; Chromium does not count."""
    if ((system or platform.system()) == 'Darwin'
            and os.access('/Applications/Google Chrome.app/Contents/MacOS/Google Chrome', os.X_OK)):
        return True
    return any(shutil.which(name, path=path) for name in ('google-chrome-stable', 'google-chrome'))


def readiness_notes(path, system=None):
    if chrome_installed(path, system):
        return []
    return ['Your agents need Google Chrome to work on websites. Get it from ' + CHROME_URL]


def browser_command(url, system=None, release=None):
    """The opener's argv or None; under WSL (by kernel `release`) it is the Windows browser."""
    system = system or platform.system()
    if system == 'Darwin':
        return ['open', url]
    if release is None:
        try:
            release = Path('/proc/sys/kernel/osrelease').read_text()
        except OSError:
            release = ''
    if 'microsoft' in release.lower():
        for opener in ('wslview', 'explorer.exe'):
            if shutil.which(opener):
                return [opener, url]
        return None
    return ['xdg-open', url] if shutil.which('xdg-open') else None


def open_browser(url):
    command = browser_command(url)
    if command is None:
        return False
    try:
        # No status check: explorer.exe exits non-zero even when it opened the page.
        subprocess.run(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       timeout=15)
    except (OSError, subprocess.SubprocessError):
        return False
    return True


COMMAND_MARKER = '# Qorqbot terminal command'


def _path_entries(path_value):
    return [Path(entry) for entry in path_value.split(os.pathsep) if entry]


def command_directory(path_value, home, system=None):
    """(directory, on_path) for the qorqbot command, writable without a password."""
    entries = _path_entries(path_value)
    if (system or platform.system()) == 'Darwin':
        for candidate in (Path('/opt/homebrew/bin'), Path('/usr/local/bin')):
            if candidate in entries and candidate.is_dir() and os.access(candidate, os.W_OK):
                return candidate, True
    local = Path(home) / '.local/bin'
    return local, local in entries


def install_command(root, directory=None, remove=False, path_value=None, home=None):
    """Never replaces or removes a file without COMMAND_MARKER."""
    path_value = os.environ.get('PATH', os.defpath) if path_value is None else path_value
    home = Path(home or os.environ.get('HOME') or Path.home())
    if directory is None:
        directory, on_path = command_directory(path_value, home)
    else:
        directory = Path(directory)
        on_path = directory in _path_entries(path_value)
    target = directory / 'qorqbot'
    owned = target.is_file() and not target.is_symlink() and COMMAND_MARKER in target.read_text(errors='replace')
    if (target.exists() or target.is_symlink()) and not owned:
        raise RuntimeError(f'{target} already exists and was not created by Qorqbot; it was left unchanged')
    if remove:
        if owned:
            target.unlink()
            return f'Removed {target}'
        return f'There is no qorqbot command in {directory}'
    directory.mkdir(parents=True, exist_ok=True)
    temporary = directory / '.qorqbot.new'
    temporary.write_text(f"#!/bin/sh\n{COMMAND_MARKER}. Runs the installation in the folder below.\n"
                         f"exec {shlex.quote(str(root / 'qorqbot'))} \"$@\"\n")
    temporary.chmod(0o755)
    temporary.replace(target)
    message = f'Installed {target}. Run qorqbot from any folder to start Qorqbot and open it in your browser.'
    if not on_path:
        message += (f'\n{directory} is not on your PATH yet. Add this line to your shell profile, then open a new '
                    f'terminal:\n  export PATH="{directory}:$PATH"')
    return message


def default_port(run_dir):
    """The last used port: agents keep the dashboard address they were started with."""
    try:
        value = (run_dir / 'port').read_text().strip()
    except OSError:
        return 1049
    return int(value) if value.isdigit() and 1024 <= int(value) <= 65535 else 1049


def require_platform(runtime):
    target = read_json(runtime / 'PAYLOAD.json').get('platform', 'ubuntu24-x86_64')
    if target == 'ubuntu24-x86_64' and platform.system() == 'Linux' and platform.machine() == 'x86_64':
        return
    chip = {'macos14-arm64': 'arm64', 'macos14-x86_64': 'x86_64'}.get(target)
    if chip and platform.system() == 'Darwin' and platform.machine() == chip:
        version = platform.mac_ver()[0].split('.')[0]
        if version.isdigit() and int(version) >= 14:
            return
    raise RuntimeError('This archive targets ' + target + '; use the download for this operating system and CPU.')


def _inspect_darwin(root, *arguments):
    # psutil is only in the installation's environment (the previous one while an update is being recovered).
    python = next((root / name / 'venv/bin/python' for name in ('runtime', '.previous-runtime')
                   if (root / name / 'ENVIRONMENT.json').is_file()
                   and (root / name / 'venv/bin/python').is_file()), None)
    if python is None:
        raise RuntimeError('A completed Python environment is needed to inspect macOS processes safely. '
                           'For a fresh download, run ./qorqbot setup first.')
    try:
        result = subprocess.run([str(python), '-I', '-B', '-m', 'qorqut.process_info', *map(str, arguments)],
                                capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.SubprocessError) as error:
        raise RuntimeError('Unable to run macOS process inspection safely') from error
    if result.returncode == 3 and arguments[0] == 'identity':
        return None
    if result.returncode:
        raise RuntimeError('Unable to verify macOS process ownership: ' + result.stderr.strip())
    return result.stdout.strip()


def _terminal_sockets(root):
    """tmux sockets under .run that something still answers on; leftovers are ignored."""
    live = []
    for path in sorted((root / '.run').glob('tmux-*/*')):
        probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            probe.settimeout(2)
            probe.connect(str(path))
            live.append(path)
        except OSError:
            continue
        finally:
            probe.close()
    return live


MODE_FILE = 'instance/operations/.runtime/managed-agents/runtime.json'


def read_mode(root):
    """'terminal' or 'managed', by the rule of qorqut.managed_runtime.mode, which is not importable here."""
    try:
        path = Path(root) / MODE_FILE
        if path.stat().st_size > 4096:
            return 'managed'
        value = json.loads(path.read_text())
    except (OSError, ValueError):
        return 'managed'
    if isinstance(value, dict) and value.get('schema_version') == 1 and value.get('mode') == 'terminal':
        return 'terminal'
    return 'managed'


def require_terminal_socket_room(root, run_dir):
    """A Unix socket path must stay under 104 bytes."""
    if read_mode(root) == 'terminal' and len(os.fsencode(run_dir / f'tmux-{os.getuid()}/qorqut')) >= 104:
        raise RuntimeError('Choose a shorter installation path so local terminal sockets fit '
                           '(roughly 50 characters or fewer)')


def _terminal_sessions(root, env=None):
    env = dict(os.environ if env is None else env)
    env['TMUX_TMPDIR'] = str(Path(root) / '.run')
    env.pop('TMUX', None)
    executable = shutil.which('tmux', path=env.get('PATH'))
    if not executable:
        if _terminal_sockets(Path(root)):
            raise ValueError('tmux is unavailable and terminal sockets remain; restore tmux and close this '
                             'installation’s terminals.')
        return []
    found = []
    unproven = 'Could not prove that this installation’s agent terminals are stopped'
    for name in ('qorqut', 'bazarlyk'):  # bazarlyk: the pre-rename socket name
        try:
            result = subprocess.run([executable, '-L', name, 'list-sessions', '-F', '#{session_name}'],
                                    env=env, capture_output=True, text=True, timeout=20)
        except (OSError, subprocess.SubprocessError) as error:
            raise ValueError(unproven) from error
        if result.returncode == 0:
            found.extend(line for line in result.stdout.splitlines() if line.strip())
        elif not any(text in result.stderr.lower() for text in ('no server running', 'no such file or directory')):
            raise ValueError(unproven)
    return found


def require_no_terminal_agents(root, env=None):
    """Raise ValueError while agents may still run in terminals; nothing is ended."""
    if read_mode(root) == 'terminal':
        if _terminal_sessions(root, env):
            raise ValueError('Agents of this installation run in terminals, and some are running now. Under Settings > '
                             'Agents, switch to Managed sessions, or close the agents’ terminals yourself. Then update '
                             'again.')
        return
    live = _terminal_sockets(root)
    if live:
        raise ValueError('Some agents of this installation still run in the old terminal mode ('
                         + ', '.join(map(str, live)) + '). Run the managed cutover first (python -m '
                         'qorqut.migration.managed_cutover), then update. If only your own Terminal view is left there, '
                         'close it, or end that server with: tmux -S <socket> kill-server')


def stop_managed_hosts(root, env, timeout=30):
    """Close all managed agent sessions through the installed runtime and return its report."""
    python = root / 'runtime/venv/bin/python'
    if not python.is_file():
        return {}
    try:
        done = subprocess.run([str(python), '-I', '-B', '-m', 'qorqut.managed_runtime.shutdown',
                               '--instance-root', str(root / 'instance'), '--timeout', str(timeout)],
                              env=env, cwd=root, capture_output=True, text=True, timeout=timeout + 60)
    except (OSError, subprocess.SubprocessError) as error:
        raise ValueError('Could not close this installation’s running agents; close them from the dashboard '
                         'first') from error
    try:
        report = json.loads(done.stdout.strip().splitlines()[-1])
    except (IndexError, ValueError):
        report = None
    if done.returncode != 0 or not isinstance(report, dict) or not report.get('ok'):
        left = ', '.join(report.get('remaining', ())) if isinstance(report, dict) else ''
        raise ValueError('Running agents could not be closed' + (' (' + left + ')' if left else '')
                         + '. Stop Qorqbot, wait a minute and try again.')
    return report


def installation_processes(root):
    """PIDs of this installation's processes, detached tools and system executables included."""
    if platform.system() == 'Darwin':
        listed = _inspect_darwin(root, 'owned', root, '--exclude-pid', os.getpid())
        return [item['pid'] for item in json.loads(listed)]
    found = []
    marker = ('QORQUT_FOLDER_ROOT=' + str(root)).encode()
    for process in Path('/proc').iterdir():
        if not process.name.isdigit() or int(process.name) == os.getpid():
            continue
        try:
            if process.stat().st_uid == os.getuid() and (
                    (process / 'exe').resolve().is_relative_to(root)
                    or marker in (process / 'environ').read_bytes().split(b'\0')):
                found.append(int(process.name))
        except (OSError, ValueError):
            continue
    return found


def stop_agent_browsers(root, timeout=30, grace=5):
    """SIGTERM only this installation's browser supervisors whose identity still matches their own record."""
    records = sorted((root / 'instance/operations/.runtime/agent-browsers').glob('*/ready.json'))
    if not records:
        return
    owned = set(installation_processes(root))

    def running(pid, recorded):
        current = identity(pid)
        return bool(current) and current['boot'] + ':' + current['start'] == recorded

    signalled = []
    for record in records:
        try:
            saved = read_json(record)
            pid, recorded = saved['supervisor_pid'], saved['supervisor_identity']
            if isinstance(pid, int) and pid in owned and running(pid, recorded):
                os.kill(pid, signal.SIGTERM)
                signalled.append((pid, recorded))
        except (OSError, ValueError, KeyError, TypeError, RuntimeError):
            continue
    if not signalled:
        return
    deadline = time.monotonic() + timeout
    while signalled and time.monotonic() < deadline:
        try:
            signalled = [item for item in signalled if running(*item)]
        except RuntimeError:
            break
        if signalled:
            time.sleep(.2)
    deadline = time.monotonic() + grace
    while time.monotonic() < deadline and installation_processes(root):
        time.sleep(.5)


def prepare(root, env):
    runtime = root / 'runtime'
    marker = runtime / 'ENVIRONMENT.json'
    if marker.exists():
        if read_json(marker)['root'] != str(root):
            raise RuntimeError('This installation has moved. Restore its original folder before starting it.')
        return
    if (root / INITIALIZATION_RECEIPT).exists():
        print('Preparing Qorqbot from the bundled files…', flush=True)
    verify(runtime)
    venv = runtime / 'venv'
    python = venv / 'bin/python'
    if 'venv' in bundled(runtime):
        if not python.is_file():
            raise RuntimeError('This package is incomplete: its Python environment is missing. Download Qorqbot again.')
    else:
        if venv.exists():
            raise RuntimeError('An incomplete Python environment remains in runtime/venv. Keep it for diagnosis; '
                               'setup was not retried.')
        require_prerequisites(env)
        log = setup_log(root)
        run([sys.executable, '-I', '-B', '-m', 'venv', '--copies', venv], env=env, cwd=root, log=log)
        run([python, '-I', '-B', '-m', 'pip', 'install', '--no-index', '--no-compile',
             '--find-links', runtime / 'wheelhouse', '--find-links', runtime / 'wheels',
             '--require-hashes', '-r', runtime / 'requirements.lock'], env=env, cwd=root, log=log)
        run([python, '-I', '-B', '-m', 'pip', 'check'], env=env, cwd=root, log=log)
    save_json(marker, {'format': 1, 'root': str(root)})


def initialize_check(root, env):
    """The receipt of an existing instance, unchanged."""
    receipt = root / INITIALIZATION_RECEIPT
    if not receipt.exists():
        raise RuntimeError('The instance has no successful initialization receipt')
    record = read_json(receipt)
    if record.get('state') != 'initialized' or record.get('instance_root') != str(root / 'instance'):
        raise RuntimeError('The existing instance is incomplete or belongs to a different folder')
    return record


def _migrate_extensions(root, env):
    for migrate in (migrate_treg, migrate_openrouter, migrate_slack, migrate_whatsapp, migrate_telegram,
                    migrate_google, migrate_mail, migrate_fastmail):
        migrate(root, env)


def migrate_instance(root, env):
    """Writes instance data: an update calls it only after saving the instance, before its final check."""
    record = initialize_check(root, env)
    ensure_context_repository(root, env, record)
    _migrate_extensions(root, env)
    return record


def initialize(root, env):
    runtime, instance = root / 'runtime', root / 'instance'
    receipt = root / INITIALIZATION_RECEIPT
    if receipt.exists():
        record = initialize_check(root, env)
        migrate_instance(root, env)
        return record
    if instance.exists() and any(instance.iterdir()):
        raise RuntimeError('The instance folder is not empty and has no successful initialization receipt; nothing '
                           'was replaced')
    run([runtime / 'venv/bin/python', '-I', '-B', '-m', 'qorqut.bootstrap.initialize',
         '--prepared-root', runtime, '--instance-root', instance], env=env, cwd=root, log=setup_log(root))
    keep_setup_log(root)
    (instance / 'config/operational-timezone').write_text(env['QORQUT_TIMEZONE'] + '\n')
    (root / OWN_CLIENT_HOMES).write_text('1\n')
    _migrate_extensions(root, env)
    return read_json(receipt)


def ensure_context_repository(root, env, record):
    """Creates the Context store once for installations that predate it."""
    instance = root / 'instance'
    if (instance / 'operations/context-graph').exists():
        return
    command = [root / 'runtime/venv/bin/python', '-I', '-B', '-m', 'qorqut.bootstrap.context_repository',
               '--instance-root', instance]
    for name, location in record['components'].items():
        command.extend(['--component', f'{name}={location}'])
    run(command, env=env, cwd=root, log=setup_log(root))


# Factories an installation made before the extension contract may still name in config/extensions.json.
TREG_FACTORY = 'qorqut_treg.extension:create'
OPENROUTER_FACTORY = 'qorqut_openrouter.extension:create'
WHATSAPP_FACTORY = 'qorqut_whatsapp.extension:create'
TELEGRAM_FACTORY = 'qorqut_telegram.extension:create'
GOOGLE_FACTORY = 'qorqut_google.extension:create'
SLACK_FACTORY = 'qorqut_slack.extension:create'
FASTMAIL_FACTORY = 'qorqut_fastmail.extension:create'
GOOGLE_CALENDAR_FACTORY = 'qorqut_google_calendar.extension:create'  # retired, part of Google now
BUNDLED_FACTORIES = frozenset({TREG_FACTORY, OPENROUTER_FACTORY, WHATSAPP_FACTORY, TELEGRAM_FACTORY, GOOGLE_FACTORY,
                               SLACK_FACTORY, FASTMAIL_FACTORY})


def _run_carry_over(root, instance, env, module, failure):
    """True means attempted, not succeeded."""
    try:
        finished = subprocess.run(
            [root / 'runtime/venv/bin/python', '-I', '-B', '-m', module, '--instance-root', instance],
            env=env, cwd=root)
    except OSError:
        finished = None
    if finished is None or finished.returncode != 0:
        print(failure, file=sys.stderr)
    return True


def _carry_selected(root, env, module, failure, factories, old_files=()):
    """This system Python only looks for something old; `module` in the installation's Python carries it. Never raises."""
    instance = root / 'instance'
    config = instance / 'config/extensions.json'
    try:
        if not config.is_file():
            return False
        selected = read_json(config)
        entries = selected.get('extensions') if isinstance(selected, dict) else None
        if not isinstance(entries, list):
            raise ValueError('the selection is not readable')
    except (OSError, ValueError):
        print(failure, file=sys.stderr)
        return False
    if (any(isinstance(item, dict) and item.get('factory') in factories for item in entries)
            or any(os.path.lexists(instance / name) for name in old_files)):
        return _run_carry_over(root, instance, env, module, failure)
    return False


TREG_CARRY_FAILED = ("treg's old settings could not be fully carried over; what was left in place is tried again at "
                     "the next start.")


def migrate_treg(root, env):
    return _carry_selected(root, env, 'qorqut.bootstrap.treg_carry_over', TREG_CARRY_FAILED, (TREG_FACTORY,),
                           ('config/treg-key',))


OPENROUTER_CARRY_FAILED = ("OpenRouter's old settings could not be fully carried over; what was left in place is tried "
                           "again at the next start.")


def migrate_openrouter(root, env):
    return _carry_selected(root, env, 'qorqut.bootstrap.openrouter_carry_over', OPENROUTER_CARRY_FAILED,
                           (OPENROUTER_FACTORY,), ('config/openrouter-key',))


SLACK_CARRY_FAILED = ("Slack's old connection could not be fully carried over; what was left in place is tried again at "
                      "the next start.")


def migrate_slack(root, env):
    return _carry_selected(root, env, 'qorqut.bootstrap.slack_carry_over', SLACK_CARRY_FAILED, (SLACK_FACTORY,),
                           ('private/slack/connection.json',))


WHATSAPP_CARRY_FAILED = ("WhatsApp's old files could not be fully carried over; what was left in place is tried again at "
                         "the next start.")


def migrate_whatsapp(root, env):
    return _carry_selected(root, env, 'qorqut.bootstrap.whatsapp_carry_over', WHATSAPP_CARRY_FAILED,
                           (WHATSAPP_FACTORY,),
                           ('config/whatsapp-personal.json', 'private/whatsapp-personal-send.key',
                            'private/whatsapp-setup.json', 'private/whatsapp'))


TELEGRAM_CARRY_FAILED = ("Telegram's old set-up could not be fully carried over; what was left in place is tried again at "
                         "the next start.")
TELEGRAM_CONFIG_ENV = 'QORQUT_TELEGRAM_CONFIG_FILE'


def migrate_telegram(root, env):
    return _carry_selected(root, env, 'qorqut.bootstrap.telegram_carry_over', TELEGRAM_CARRY_FAILED,
                           (TELEGRAM_FACTORY,))


GOOGLE_CARRY_FAILED = ("Google's old settings could not be fully carried over; what was left in place is tried again at the "
                       "next start.")


def migrate_google(root, env):
    return _carry_selected(root, env, 'qorqut.bootstrap.google_carry_over', GOOGLE_CARRY_FAILED,
                           (GOOGLE_FACTORY, GOOGLE_CALENDAR_FACTORY))


MAIL_CARRY_FAILED = ("The email engine's old files could not be fully carried over; what was left in place is tried again at "
                     "the next start.")


def migrate_mail(root, env):
    """The engine never had a selection entry; only its old private folder shows it."""
    instance = root / 'instance'
    if not os.path.lexists(instance / 'private/mail-engine'):
        return False
    return _run_carry_over(root, instance, env, 'qorqut.bootstrap.mail_carry_over', MAIL_CARRY_FAILED)


FASTMAIL_CARRY_FAILED = ("Fastmail's old settings could not be fully carried over; what was left in place is tried again at "
                         "the next start.")


def migrate_fastmail(root, env):
    return _carry_selected(root, env, 'qorqut.bootstrap.fastmail_carry_over', FASTMAIL_CARRY_FAILED,
                           (FASTMAIL_FACTORY,))


def calendar_connect_command(root, remaining):
    """There is no Google wheel, so the helper runs from the extension's source folder."""
    runner = ("import runpy, sys; sys.path.insert(0, sys.argv.pop(1)); "
              "runpy.run_module('qorqut_google.calendar_connect', run_name='__main__')")
    return [root / 'runtime/venv/bin/python', '-I', '-B', '-c', runner,
            str(root / 'runtime/src/qorqut-code/extensions/google/code'), *remaining,
            '--config', root / 'instance/config/calendar.json', '--instance-root', root / 'instance']


def identity(pid):
    """{'boot', 'start'} of a live process, or None."""
    if platform.system() == 'Darwin':
        value = _inspect_darwin(Path(__file__).resolve().parent.parent, 'identity', pid)
        if value is None:
            return None
        boot, separator, start = value.rpartition(':')
        if not separator or not boot or not start:
            raise RuntimeError('macOS process inspection returned an invalid identity')
        return {'boot': boot, 'start': start}
    try:
        fields = Path(f'/proc/{pid}/stat').read_text().rsplit(')', 1)[1].split()
        if fields[0] == 'Z':
            return None
        return {'boot': Path('/proc/sys/kernel/random/boot_id').read_text().strip(), 'start': fields[19]}
    except (OSError, IndexError):
        return None


def active(path):
    """The saved record at `path` while its process is still the same one, else None."""
    try:
        saved = read_json(path)
        return saved if identity(saved['pid']) == saved['identity'] else None
    except (OSError, ValueError, KeyError):
        return None


def require_completed_extension_installs(runtime):
    for journal in sorted((runtime / 'optional-install').glob('*/install.json')):
        if read_json(journal).get('phase') not in {'complete', 'refused'}:
            raise RuntimeError('An optional extension installation is incomplete. Resume the same extension-install '
                               'command with --resume before starting Qorqbot.')


def require_completed_update(root):
    journal = root / '.run/update.json'
    if journal.exists() and read_json(journal).get('phase') not in {'complete', 'restored-before-start'}:
        raise RuntimeError('An update was interrupted. Run ./qorqbot update --recover before starting Qorqbot.')


def read_update_request(root):
    """The valid request or None; an invalid one is renamed aside."""
    path = root / '.run/update-request.json'
    try:
        request = read_json(path)
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        request = None
    if isinstance(request, dict) and set(request) == {'format', 'version', 'archive', 'sha256', 'port'}:
        version, archive, digest, port = (request[key] for key in ('version', 'archive', 'sha256', 'port'))
        if (type(request['format']) is int and request['format'] == 1
                and isinstance(version, str) and re.fullmatch(r'\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?', version)
                and isinstance(archive, str) and isinstance(digest, str) and re.fullmatch(r'[0-9a-f]{64}', digest)
                and type(port) is int and 1024 <= port <= 65535):
            try:
                candidate = Path(archive)
                if (candidate.is_absolute() and not candidate.is_symlink() and candidate.is_file()
                        and candidate.resolve(strict=True).parent == (root / '.updates/downloads').resolve(strict=True)):
                    return request
            except (OSError, ValueError, RuntimeError):
                pass
    path.rename(path.with_name('update-request.refused-' + uuid.uuid4().hex + '.json'))
    return None


# Exit codes of the service (qorqut/service/restart.py and no_room.py); NO_ROOM_TEXT equals the latter's.
RESTART = getattr(os, "EX_TEMPFAIL", 75)  # Windows lacks os.EX_TEMPFAIL
NO_ROOM = 74
NO_ROOM_TEXT = ('Qorqbot does not start. It could not write to the disk. The disk may be full. Free some space. '
                'Then start Qorqbot again.')


def _ask_installed(root, env, module, options, failure, **run_options):
    """The JSON answer of one of the installed version's own commands."""
    done = subprocess.run([str(root / 'runtime/venv/bin/python'), '-I', '-B', '-m', module,
                           '--instance-root', str(root / 'instance'), *options],
                          env={**env, 'QORQBOT_COMMAND': shlex.quote(str(root / 'qorqbot'))},
                          capture_output=True, text=True, **run_options)
    try:
        return json.loads(done.stdout)
    except ValueError:
        raise RuntimeError(failure + done.stderr.strip()[-2000:]) from None


def _gate(root, env, command, *options):
    return _ask_installed(root, env, 'qorqut.storage.maintenance_gate',
                          ['--extensions-config', str(root / 'instance/config/extensions.json'), *options, command],
                          'This installation could not be checked: ', cwd=root, timeout=120)


def _stopped_state(root, env):
    if not (root / INITIALIZATION_RECEIPT).exists():
        return {}
    try:
        return _gate(root, env, 'status').get('result') or {}
    except (OSError, RuntimeError, subprocess.SubprocessError):
        return {}


def _backup_or_restore(root, env, command, options):
    answer = _ask_installed(root, env, 'qorqut.storage.' + command,
                            ['--prepared-root', str(root / 'runtime'), *options], f'The {command} did not run: ')
    if not answer['ok']:
        raise RuntimeError(answer['error']['message'])
    return answer['result']['text']


def running_notices(url):
    """The running Qorqbot's backup notices; [] when it does not answer."""
    try:
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(
                url.rstrip('/') + '/api/root/backup-notices', timeout=5) as answer:
            return [notice['text'] for notice in json.load(answer)['data']['notices']]
    except (OSError, ValueError, KeyError, TypeError):
        return []


def run_service(argv, *, env, cwd, log, state, url, show):
    """Run the service until it stops, restarting it on RESTART; returns the exit status.

    `state` holds this launcher's pid record for the whole run. A pending update request execs the updater instead.
    """
    def start():
        return subprocess.Popen(list(map(str, argv)), env={**env, 'QORQBOT_IN_APP_UPDATE': '1'},
                                cwd=cwd, stdout=log, stderr=log)

    def end():
        if child.poll() is None:
            child.terminate()
            child.wait(timeout=30)

    child = start()
    stop_requested = False

    def stop(signum, frame):
        nonlocal stop_requested
        stop_requested = True
        if child.poll() is None:
            child.send_signal(signal.SIGTERM)

    for number in (signal.SIGTERM, signal.SIGINT):
        signal.signal(number, stop)
    save_json(state, {'pid': os.getpid(), 'identity': identity(os.getpid()), 'url': url,
                      'terminal': sys.stdin.isatty()})
    # A stop may end the child by re-raising the signal; that is still a successful exit.
    stopped = (0, -signal.SIGTERM, -signal.SIGINT)
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        restarted = False
        while True:
            for _ in range(300):
                if child.poll() is not None:
                    if stop_requested and child.returncode in stopped:
                        return 0
                    raise RuntimeError(
                        (NO_ROOM_TEXT if child.returncode == NO_ROOM else _stopped_state(cwd, env).get('advice'))
                        or 'Qorqbot exited during startup. Details are in instance/logs/application.log')
                try:
                    with opener.open(url, timeout=1) as response:
                        if response.status == 200:
                            break
                except OSError:
                    time.sleep(.2)
            else:
                end()
                raise RuntimeError('Qorqbot did not become ready. Details are in instance/logs/application.log')
            if restarted:
                print(f'Qorqbot restarted and is running at {url}', flush=True)
            else:
                print(f'Qorqbot is running at {url}\nKeep this window open while you use Qorqbot. Press Ctrl+C to stop it.',
                      flush=True)
                if sys.stdout.isatty():
                    for note in readiness_notes(env.get('PATH')):
                        print(note, flush=True)
                if show and not open_browser(url):
                    print('Open the address above in your browser.', flush=True)
            code = child.wait()
            if code == RESTART and not stop_requested:
                request = read_update_request(cwd)
                if stop_requested:
                    (cwd / '.run/update-request.json').unlink(missing_ok=True)
                    return 0
                if request:
                    sys.stdout.flush()
                    sys.stderr.flush()
                    log.flush()
                    command = str(cwd / 'qorqbot')
                    os.execv(command, [command, 'update', '--apply-request'])
                child, restarted = start(), True
                if stop_requested:  # arrived while the child was being replaced
                    child.send_signal(signal.SIGTERM)
                continue
            if stop_requested and code in (*stopped, RESTART):
                (cwd / '.run/update-request.json').unlink(missing_ok=True)
                return 0
            return code if code >= 0 else 128 - code
    finally:
        end()
        state.unlink(missing_ok=True)


def failure_text(error):
    number = error.errno if isinstance(error, OSError) else None
    if number in (errno.ENOSPC, errno.EDQUOT):
        return 'The disk is full. Free some space. Then try again.'
    return NO_ROOM_TEXT if number == errno.EIO else str(error)


def main(argv=None):
    parser = argparse.ArgumentParser(description='Run Qorqbot in this folder.')
    parser.add_argument('command', nargs='?', default='start',
                        choices=('start', 'stop', 'status', 'reopen', 'backup', 'restore', 'verify', 'setup',
                                 'calendar-connect', 'install-command'))
    parser.add_argument('--port', type=int, help='Local port. Defaults to the port this folder last used, first 1049.')
    parser.add_argument('--no-open', action='store_true', help='Do not open the dashboard in your browser.')
    parser.add_argument('--dir', type=Path, help='install-command: directory for the qorqbot command.')
    parser.add_argument('--remove', action='store_true', help='install-command: remove the qorqbot command.')
    parser.add_argument('--database-not-from-a-backup', action='store_true',
                        help='reopen: say that the database file was not copied here out of a backup.')
    args, remaining = parser.parse_known_args(argv)
    command = args.command
    if remaining and command not in ('calendar-connect', 'backup', 'restore'):
        parser.error('Unrecognized arguments: ' + ' '.join(remaining))
    if args.database_not_from_a_backup and command != 'reopen':
        parser.error('--database-not-from-a-backup belongs to reopen only')
    root = Path(__file__).resolve().parent.parent
    runtime = root / 'runtime'
    if command == 'install-command':
        print(install_command(root, args.dir, args.remove))
        return 0
    show = command == 'start' and not args.no_open and sys.stdout.isatty()
    require_platform(runtime)
    os.umask(0o077)
    run_dir = root / '.run'
    run_dir.mkdir(mode=0o700, exist_ok=True)
    if len(os.fsencode(run_dir / 'c/org.chromium.Chromium.XXXXXX/SingletonSocket')) >= 104:
        raise RuntimeError('Choose a shorter installation path so the browser sockets fit (roughly 50 characters or '
                           'fewer)')
    require_terminal_socket_room(root, run_dir)
    state = run_dir / 'app.json'
    existing = active(state)
    if args.port is None:
        args.port = default_port(run_dir)
    if command == 'status':
        # The desktop app reads "from Terminal" to leave such a server running when it quits.
        print(('Running at ' + existing['url'] + (' from Terminal' if existing.get('terminal') else ''))
              if existing else 'Stopped')
        told = _stopped_state(root, os.environ)
        if existing:
            told = {**told, 'notices': running_notices(existing['url']), 'advice': None}
        for text in (*told.get('notices', ()), told.get('advice'), told.get('backup_place')):
            if text:
                print(text)
        return 0 if existing else 1
    if command == 'stop':
        if existing:
            os.kill(existing['pid'], signal.SIGTERM)
            for _ in range(300):
                if not active(state):
                    break
                time.sleep(.1)
            else:
                raise RuntimeError('Qorqbot is still shutting down; no process was forcibly terminated')
        print('Stopped')
        return 0
    if command == 'verify':
        verify(runtime)
        print('Package checksums verified')
        return 0
    if command == 'start' and existing:
        print('Qorqbot is already running at ' + existing['url'], flush=True)
        if show:
            open_browser(existing['url'])
        return 0
    if command in ('reopen', 'backup', 'restore') and existing:
        raise RuntimeError('Qorqbot is running. Stop it first with ./qorqbot stop')
    if command in ('reopen', 'backup') and not (root / INITIALIZATION_RECEIPT).exists():
        raise RuntimeError('Qorqbot is not set up in this folder yet, so there is nothing to '
                           + ('open' if command == 'reopen' else 'back up'))
    with (run_dir / 'app.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError('Qorqbot is already starting or running from this folder') from None
        require_completed_extension_installs(runtime)
        require_completed_update(root)
        env = environment(root, runtime / 'setup-state')
        require_prerequisites(env, self_contained=bool(bundled(runtime)))
        if command == 'restore':  # before the set-up: a lost installation must not be replaced by a new one
            prepare(root, env)
            print('This can take some minutes.', flush=True)
            print(_backup_or_restore(root, env, 'restore', remaining))
            return 0
        if not (root / INITIALIZATION_RECEIPT).exists():
            print('Setting up Qorqbot for the first time. This takes about half a minute.', flush=True)
        prepare(root, env)
        record = initialize(root, env)
        home = root / 'instance/home'
        if command == 'reopen':
            options = ['--database-not-from-a-backup'] if args.database_not_from_a_backup else []
            answer = _gate(root, environment(root, home), 'open', *options)
            if not answer.get('ok'):
                raise RuntimeError(answer['error']['message'])
            if answer['result']['state'] == 'already_open':
                print('Qorqbot was not closed. Nothing was changed. Run ./qorqbot to start.')
            else:
                left = answer['result'].get('unfinished_changes')
                print('Qorqbot is open again. '
                      + ('The next start finishes the changes that were cut off. ' if left else '')
                      + 'Run ./qorqbot to start.')
            return 0
        if command == 'backup':
            print('This can take some minutes.', flush=True)
            print(_backup_or_restore(root, environment(root, home), 'backup', remaining))
            return 0
        try:
            _, browser_problem = ensure_agent_browser(root)
        except (RuntimeError, OSError, KeyError, tarfile.TarError, subprocess.SubprocessError) as error:
            browser_problem = 'The browser tool for agents could not be installed: ' + str(error)
        if browser_problem:
            print(browser_problem, flush=True)
        if command == 'calendar-connect':
            env = environment(root, home)
            run(calendar_connect_command(root, remaining), env=env, cwd=root)
            print('Google Calendar is connected. Start Qorqbot normally.')
            return 0
        if command == 'setup':
            print('Qorqbot is ready. Run ./qorqbot to start.')
            return 0
        if not 1024 <= args.port <= 65535:
            raise RuntimeError('Choose a port from 1024 to 65535')
        with socket.socket() as probe:
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                probe.bind(('127.0.0.1', args.port))
            except OSError:
                raise RuntimeError(f'Port {args.port} is in use by another program. Close it, or start with --port '
                                   'and a free port.') from None
        (run_dir / 'port').write_text(f'{args.port}\n')
        env = environment(root, home)
        argv = [runtime / 'venv/bin/python', '-I', '-B', '-m', 'qorqut.service',
                '--workspace', runtime / 'src', '--instance-root', root / 'instance',
                '--extensions-config', root / 'instance/config/extensions.json',
                '--token-file', root / 'instance/config/owner-token', '--host', '127.0.0.1', '--port', str(args.port)]
        for name, location in record['components'].items():
            argv.extend(['--component', f'{name}={location}'])
        logdir = root / 'instance/logs'
        logdir.mkdir(mode=0o700, exist_ok=True)
        with (logdir / 'application.log').open('ab') as log:
            return run_service(argv, env=env, cwd=root, log=log, state=state, url=f'http://127.0.0.1:{args.port}',
                               show=show)


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        print('Qorqbot: ' + failure_text(error), file=sys.stderr)  # last line: the Mac app shows the end of this log
        raise SystemExit(1)
