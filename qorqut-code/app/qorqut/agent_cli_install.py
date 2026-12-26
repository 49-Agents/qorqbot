from __future__ import annotations

import base64
import errno
import hashlib
import os
from pathlib import Path
import re
import shutil
import subprocess
import tarfile
import threading
import time
import urllib.request

from qorqut_system import platform, private_files, programs

PROVIDERS = ('claude', 'codex')
VERSIONS = {'claude': '2.1.327', 'codex': '0.170.0'}
EXECUTABLE_ENVIRONMENT = {'claude': 'QORQUT_CLAUDE_EXECUTABLE', 'codex': 'QORQUT_CODEX_EXECUTABLE'}
NAMES = {'claude': 'Claude Code', 'codex': 'Codex'}
VERSION_OUTPUT = {'claude': '{version} (Claude Code)', 'codex': 'codex-cli {version}'}
_REGISTRY = 'https://registry.npmjs.org/'
# oldest CLI of the owner's own that is used; bootstrap/preparation.py takes its minimums from here
MINIMUM_VERSIONS = {'claude': (2, 1, 263), 'codex': (0, 170, 0)}
VERSION_TIMEOUT = 5  # seconds
FAILED_VERSION_RETRY = 600  # seconds
STALE_WORK = 3600  # seconds without change before a leftover download folder is swept
CHUNK = 1024 * 1024
HEADROOM = 200 * 1024 * 1024


# (registry path, npm sha512, tarball bytes, unpacked bytes, folder in the tarball to install);
# must equal app/tools/native_clis/package-lock.json
_TARGETS = {
    'claude': {
        'darwin-arm64': (
            '@anthropic-ai/claude-code-darwin-arm64/-/claude-code-darwin-arm64-2.1.327.tgz',
            'LAK6PYjIZLxLMqhjj/R4bexyKqItk8RXtyUpIHPpgs3opSBzNb7AszbbN3hfdyoyf0VacA2hThVsnDkkpz9R7g==',
            160673864, 354515681, 'package/'),
        'darwin-x64': (
            '@anthropic-ai/claude-code-darwin-x64/-/claude-code-darwin-x64-2.1.327.tgz',
            'QNGpfnwjftqzx1otsZjD9f+PAyo7PBomfnB+yNBgZ911o/1ERu9S5n5oNL3jeJTGV2pLbrVRCx/yg2X4/zkqOA==',
            167418786, 369296313, 'package/'),
        'linux-x64': (
            '@anthropic-ai/claude-code-linux-x64/-/claude-code-linux-x64-2.1.327.tgz',
            'uJ24I+t47cpQjeo31ZrHepsFQ8QUsLjCxmDxLshMjYHEtoxhQdgKc4iuViQDaKpFqn3puR85gwHlLj4e7s+1iQ==',
            172287003, 372905050, 'package/'),
    },
    'codex': {
        'darwin-arm64': (
            '@openai/codex/-/codex-0.170.0-darwin-arm64.tgz',
            'sQyOGJabAUTEWCKe1O6GNsE7NKnHCHSjzLrazfYUgw8OFsFDeAQGVEwzvpXTK1yW1hJiLLAMRzC/W2Vu7m9DwQ==',
            154915137, 380125886, 'package/vendor/aarch64-apple-darwin/'),
        'darwin-x64': (
            '@openai/codex/-/codex-0.170.0-darwin-x64.tgz',
            'lniwntVB9YaCQNNaTgpLxVvABkrnZDCO/UZf3z7POwH71ikkVNi7NxBrfl6aSIS9b3UBJKxjPlAm3qeIxINJVg==',
            165132536, 405142534, 'package/vendor/x86_64-apple-darwin/'),
        'linux-x64': (
            '@openai/codex/-/codex-0.170.0-linux-x64.tgz',
            '6cCZJaZL17tiTAvhd1Pirt8vsV1dP8CfG94+IHygUO4m24oYLQrIInJJLyKzcMv/uUonbu1dF2JmcXhA/s5bsg==',
            168279228, 426796850, 'package/vendor/x86_64-unknown-linux-musl/'),
    },
}
# Codex finds its sibling folders beside bin/codex, so its whole folder is installed
_ENTRY = {'claude': 'claude', 'codex': 'bin/codex'}
_LAYOUT = 'The download has an unexpected layout, so nothing was installed.'
_CANCELLED = 'The download was cancelled.'

_lock = threading.RLock()
_jobs: dict = {}
_working: set = set()  # download folders of this process's installs; never swept
_system_versions: dict = {}  # (path, mtime_ns) -> (version tuple or None, monotonic time read)


class Cancelled(Exception):
    pass


class InstallProblem(Exception):
    """The text is shown to the owner as it is."""


def _check(provider):
    if provider not in PROVIDERS:
        raise ValueError('Unknown provider: ' + repr(provider))
    return provider


def target_name(system=None, machine=None):
    system, machine = system or platform.system_name(), (machine or platform.machine()).lower()
    arch = 'arm64' if machine in ('arm64', 'aarch64') else 'x64' if machine in ('x86_64', 'amd64') else None
    if system == 'Darwin' and arch:
        return 'darwin-' + arch
    return 'linux-x64' if system == 'Linux' and arch == 'x64' else None


def package(provider, target):
    """(url, sha512, size, unpacked, root), or None."""
    row = _TARGETS[_check(provider)].get(target)
    return None if row is None else (_REGISTRY + row[0], *row[1:])


def folder_root(environ=None):
    value = (os.environ if environ is None else environ).get('QORQUT_FOLDER_ROOT')
    return Path(value) if value and Path(value).is_absolute() else None


def install_directory(provider, root):
    return Path(root) / 'tools' / f'{_check(provider)}-{VERSIONS[provider]}'


def managed_path(provider, root):
    return install_directory(provider, root) / _ENTRY[provider]


def current_directory(provider, root):
    return Path(root) / 'tools' / f'{_check(provider)}-current'


def stable_path(provider, root):
    return current_directory(provider, root) / _ENTRY[provider]


def installed(provider, root):
    program = managed_path(provider, root)
    try:
        return program.is_file() and os.access(program, os.X_OK)
    except OSError:
        return False


def launch_environment(provider):
    return {'DISABLE_AUTOUPDATER': '1', 'DISABLE_UPDATES': '1'} if _check(provider) == 'claude' else {}


def launch_arguments(provider):
    """Go before the caller's own arguments."""
    return ['-c', 'check_for_update_on_startup=false'] if _check(provider) == 'codex' else []


def _same_file(first, second):
    try:
        return os.path.samefile(first, second)
    except (OSError, ValueError):
        return False


def _point_current(provider, root):
    try:
        name, link = install_directory(provider, root).name, current_directory(provider, root)
        if not (os.path.islink(link) and private_files.read_link(link) == name):
            if not installed(provider, root):
                return False
            private_files.replace_link(name, link)  # fails when something else than a link is there
        return True
    except (OSError, ValueError):
        return False


def _current_is(provider, root):
    try:
        return (os.path.islink(current_directory(provider, root))
                and _same_file(stable_path(provider, root), managed_path(provider, root)))
    except (OSError, ValueError):
        return False


def _system_version(provider, path, environ, run, probe=True):
    """Version tuple of the CLI at `path`, None if unreadable, False if not yet asked and `probe` is off."""
    try:
        key = (path, os.stat(path).st_mtime_ns)
    except OSError:
        return None
    with _lock:
        cached = _system_versions.get(key)
    if cached and (cached[0] or time.monotonic() - cached[1] < FAILED_VERSION_RETRY):
        return cached[0]
    if not probe:
        return False
    version = None
    try:
        # an npm-installed client is a `#!/usr/bin/env node` script, so it needs the PATH it was looked up on
        env = {**os.environ, **{name: value for name, value in environ.items() if isinstance(value, str)},
               **launch_environment(provider)}
        output = run([path, '--version'], capture_output=True, text=True, timeout=VERSION_TIMEOUT,
                     stdin=subprocess.DEVNULL, env=env)
        found = output.returncode == 0 and re.search(r'(\d+)\.(\d+)\.(\d+)', output.stdout or '')
        if found:
            version = tuple(map(int, found.groups()))
    except (OSError, subprocess.SubprocessError, ValueError):
        pass
    with _lock:
        _system_versions[key] = (version, time.monotonic())
    return version


def _system_copy(provider, environ=None, run=subprocess.run, probe=True):
    """(`resolve` result, why the owner's own CLI is passed over); both None without one on PATH."""
    env = os.environ if environ is None else environ
    found = shutil.which(_check(provider), path=env.get('PATH'))
    if not found:
        return None, None
    path = os.path.abspath(found)
    version = _system_version(provider, path, env, run, probe)
    if version is None:
        return None, (f'The {NAMES[provider]} on this computer did not report its version, so Qorqbot will not use it. '
                      'Qorqbot can download its own copy.')
    text = '.'.join(map(str, version)) if version else None
    if version and version < MINIMUM_VERSIONS[provider]:
        minimum = '.'.join(map(str, MINIMUM_VERSIONS[provider]))
        return None, (f'The {NAMES[provider]} on this computer is too old ({text}; version {minimum} or newer is '
                      'needed). Qorqbot can download its own copy.')
    return {'path': path, 'source': 'system', 'version': text}, None


def resolve(provider, environ=None, *, run=subprocess.run, probe=True):
    """{"path", "source": override|managed|system, "version"} or None, in that order of preference."""
    env = os.environ if environ is None else environ
    root = folder_root(env)
    ours = managed_path(provider, root) if root is not None and installed(provider, root) else None
    explicit = env.get(EXECUTABLE_ENVIRONMENT[_check(provider)])
    # an override that names our own copy (also through the link) is still the managed copy
    if explicit and programs.runnable(explicit) and (ours is None or not _same_file(explicit, ours)):
        return {'path': explicit, 'source': 'override', 'version': None}
    if ours is not None:
        return {'path': str(ours), 'source': 'managed', 'version': VERSIONS[provider]}
    return _system_copy(provider, env, run, probe)[0]


def managed_launch(provider, environ=None):
    """What a session needs to start the `resolve`d copy, or None; never starts the CLI."""
    found = resolve(provider, environ, probe=False)
    if found is None:
        return None
    path = found['path']
    if found['source'] == 'managed':
        root = folder_root(environ)
        if root is not None and (_current_is(provider, root)
                                 or _point_current(provider, root) and _current_is(provider, root)):
            path = str(stable_path(provider, root))
    return {'path': path, 'bin_dir': os.path.dirname(path), 'env': launch_environment(provider),
            'args': launch_arguments(provider), 'source': found['source'], 'version': found['version']}


def _stop_if(cancelled):
    if cancelled.is_set():
        raise Cancelled()


def _download(url, destination, size, progress, cancelled, timeout=60, opener=urllib.request.urlopen):
    """Returns the base64 SHA-512."""
    digest, received = hashlib.sha512(), 0
    with opener(url, timeout=timeout) as response, destination.open('wb') as output:
        while True:
            _stop_if(cancelled)
            chunk = response.read(CHUNK)
            if not chunk:
                return base64.b64encode(digest.digest()).decode()
            received += len(chunk)
            if received > size:
                raise InstallProblem('The download is larger than expected, so nothing was installed.')
            digest.update(chunk)
            output.write(chunk)
            progress(received)


def _extract(archive, root, only, staged, cancelled=None):
    """Unpack the plain files below `root`; links, devices and escaping paths are refused. Returns their number."""
    count = 0
    with tarfile.open(archive, 'r:gz') as tarball:
        for member in tarball:
            if cancelled is not None:
                _stop_if(cancelled)
            if member.isdir() or not member.name.startswith(root):
                continue
            relative = member.name[len(root):]
            parts = relative.split('/')
            if '' in parts or '..' in parts:
                raise InstallProblem(_LAYOUT)
            if only is not None and relative not in only:
                continue
            if not member.isfile():
                raise InstallProblem(_LAYOUT)
            destination = staged.joinpath(*parts)
            destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            with tarball.extractfile(member) as source, destination.open('wb') as output:
                shutil.copyfileobj(source, output)
            private_files.set_private(destination, mode=0o755 if member.mode & 0o111 else 0o644)
            count += 1
    return count


def _sweep(tools, now=None):
    try:
        entries = list(tools.iterdir())
    except OSError:
        return
    prefixes = tuple(f'.{provider}-download-' for provider in PROVIDERS)
    now = time.time() if now is None else now
    for entry in entries:
        with _lock:
            busy = entry in _working
        if busy or not entry.name.startswith(prefixes) or entry.is_symlink() or not entry.is_dir():
            continue
        changed = 0.0
        for path in (entry, entry / 'package.tgz', entry / 'installed'):
            try:
                changed = max(changed, path.stat().st_mtime)
            except OSError:
                pass
        if now - changed > STALE_WORK:
            shutil.rmtree(entry, ignore_errors=True)


def _prune(provider, tools, keep):
    for entry in tools.glob(f'{provider}-*'):
        if entry.name != keep and re.fullmatch(provider + r'-\d+\.\d+\.\d+', entry.name) and not entry.is_symlink():
            shutil.rmtree(entry, ignore_errors=True)


def _write_problem(error, name, message):
    if error.errno == errno.ENOSPC:
        message = f'There is not enough free disk space for {name}, so nothing was installed.'
    return InstallProblem(message)


def _put_in_place(provider, root, staged, target, work):
    """Move the checked copy to `target`, moving aside anything that is no working install. True when ours is there."""
    if installed(provider, root):
        return False
    if os.path.lexists(target):
        try:
            os.replace(target, work / 'previous')
        except OSError:
            raise InstallProblem(f'{NAMES[provider]} could not be put in place: the folder {target.name} '
                                 'is in the way.') from None
    try:
        os.replace(staged, target)
    except OSError:
        if not installed(provider, root):  # else another process installed the same version first
            raise InstallProblem(f'{NAMES[provider]} could not be put in place.') from None
        return False
    return True


def install(provider, root, *, system=None, machine=None, progress=lambda received: None, cancelled=None,
            opener=urllib.request.urlopen, run=subprocess.run):
    """Returns the program's path. Raises Cancelled or InstallProblem and then leaves nothing half-installed."""
    cancelled = cancelled or threading.Event()
    target = install_directory(provider, root)
    if installed(provider, root):
        _point_current(provider, root)
        return managed_path(provider, root)
    name = NAMES[provider]
    row = package(provider, target_name(system, machine))
    if row is None:
        raise InstallProblem(f'{name} cannot be downloaded for this type of computer.')
    url, sha512, size, unpacked, inner = row
    tools = Path(root) / 'tools'
    tools.mkdir(parents=True, exist_ok=True, mode=0o700)
    _sweep(tools)
    needed = size + unpacked + HEADROOM
    if shutil.disk_usage(tools).free < needed:
        raise InstallProblem(f'There is not enough free disk space for {name} (about {needed // 2**20} MB are needed).')
    work = tools / f'.{provider}-download-{os.getpid()}-{threading.get_ident()}'
    with _lock:
        _working.add(work)
    try:
        shutil.rmtree(work, ignore_errors=True)
        work.mkdir(mode=0o700)
        archive, staged = work / 'package.tgz', work / 'installed'
        try:
            integrity = _download(url, archive, size, progress, cancelled, opener=opener)
        except OSError as error:
            raise _write_problem(error, name,
                                 f'Could not download {name}. Check the internet connection and try again.') from None
        if integrity != sha512:
            raise InstallProblem('The download did not match its expected checksum, so nothing was installed.')
        try:
            count = _extract(archive, inner, ('claude',) if provider == 'claude' else None, staged, cancelled)
        except (tarfile.TarError, EOFError):
            raise InstallProblem('The download could not be unpacked, so nothing was installed.') from None
        except OSError as error:
            raise _write_problem(error, name,
                                 f'{name} could not be written to the Qorqbot folder, so nothing was installed.') from None
        program = staged / _ENTRY[provider]
        if not count or not program.is_file():
            raise InstallProblem(_LAYOUT)
        archive.unlink()
        try:
            check = run([str(program), '--version'], capture_output=True, text=True, timeout=60,
                        stdin=subprocess.DEVNULL, env={**os.environ, **launch_environment(provider)})
        except (OSError, subprocess.SubprocessError):
            check = None
        _stop_if(cancelled)
        expected = VERSION_OUTPUT[provider].format(version=VERSIONS[provider])
        if check is None or check.returncode != 0 or expected not in check.stdout:
            raise InstallProblem(f'The downloaded {name} does not run on this computer.')
        _stop_if(cancelled)
        if _put_in_place(provider, root, staged, target, work) and cancelled.is_set():
            shutil.rmtree(target, ignore_errors=True)
            raise Cancelled()
        if _point_current(provider, root):  # old folders go only once the link no longer names them
            _prune(provider, tools, target.name)
        return managed_path(provider, root)
    finally:
        shutil.rmtree(work, ignore_errors=True)
        with _lock:
            _working.discard(work)


def status(provider, *, environ=None, system=None, machine=None, describe=True):
    """`describe` may ask the owner's own CLI for its version, to say why it is not used."""
    _check(provider)
    root = folder_root(environ)
    with _lock:
        job = _jobs.get(provider)
        running = job is not None and job['thread'].is_alive() and not job['cancel'].is_set()
        job = job and dict(job)

    def answer(phase, message=None, progress=None, version=VERSIONS[provider]):
        return {'phase': phase, 'progress': progress, 'message': message, 'version': version}

    if running:
        return answer('downloading', progress=job['progress'])
    if root is not None and installed(provider, root):
        return answer('ready', progress=100)
    if root is None:
        return answer('unsupported', 'Qorqbot can download its own copy only when it runs from its own folder.',
                      version=None)
    if package(provider, target_name(system, machine)) is None:
        return answer('unsupported', f'{NAMES[provider]} cannot be downloaded for this type of computer.',
                      version=None)
    if job and job['error']:
        return answer('error', job['error'])
    if job and job['cancel'].is_set():
        return answer('not_downloaded', _CANCELLED)
    message = job['message'] if job else None
    if message is None and describe:
        explicit = (os.environ if environ is None else environ).get(EXECUTABLE_ENVIRONMENT[provider])
        if not (explicit and programs.runnable(explicit)):
            message = _system_copy(provider, environ)[1]
    return answer('not_downloaded', message)


def _run(provider, root, job, kwargs):
    def progress(received):
        job['progress'] = min(99, received * 100 // job['size'])

    try:
        install(provider, root, progress=progress, cancelled=job['cancel'], **kwargs)
    except Cancelled:
        job['message'] = _CANCELLED
    except InstallProblem as error:
        job['error'] = str(error)
    except Exception as error:
        job['error'] = f'{NAMES[provider]} could not be installed: {error}'


def start_download(provider, *, environ=None, system=None, machine=None, **kwargs):
    _check(provider)
    where = {'environ': environ, 'system': system, 'machine': machine}
    with _lock:
        current = status(provider, describe=False, **where)
        if current['phase'] in ('downloading', 'ready', 'unsupported'):
            return current
        job = {'cancel': threading.Event(), 'progress': 0, 'error': None, 'message': None,
               'size': package(provider, target_name(system, machine))[2]}
        options = {'system': system, 'machine': machine, **kwargs}
        job['thread'] = threading.Thread(target=_run, name=f'{provider}-download', daemon=True,
                                         args=(provider, folder_root(environ), job, options))
        _jobs[provider] = job
        job['thread'].start()
    return status(provider, **where)


def cancel_download(provider, *, environ=None, system=None, machine=None, wait=5):
    _check(provider)
    with _lock:
        job = _jobs.get(provider)
    if job is not None and job['thread'].is_alive():
        job['cancel'].set()
        job['thread'].join(wait)
    return status(provider, environ=environ, system=system, machine=machine)
