#!/usr/bin/env python3
"""Update a native folder with the updater in its installed runtime.

The caller gives an archive and its SHA-256, or the launcher passes a request. runtime/ and qorqbot are replaced.
update_carry.py plans, backs up and updates instance data; the new runtime does setup and the final admission check.
The record .run/update.json goes prepared, switched, backed-up, carrying (only if needed), complete; recovery uses
restoring and restored-before-start. Updaters installed from 1.7.0 or earlier still call full initialization.

It never downloads a package or starts Qorqbot in manual mode.
It does not roll back after the new version has started.
"""
import argparse
from contextlib import closing, contextmanager, suppress
from datetime import datetime, timezone
import hashlib
import http.server
import importlib.util
import json
import os
from pathlib import Path
import shutil
import signal
import sqlite3
import subprocess
import sys
import tarfile
import threading
import time
import uuid
from urllib.parse import quote, urlsplit

try:
    import fcntl
except ImportError:  # Windows: _take_lock uses the installed system layer
    fcntl = None

FINISHED = ('complete', 'restored-before-start')


def _take_lock(stream):
    """Exclusive lock without waiting; BlockingIOError when held."""
    if fcntl is None:
        from qorqut_system import locks
        locks.acquire(stream, exclusive=True, wait=False)
    else:
        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def load_launcher(runtime):
    return _load('qorqbot_launcher', runtime / 'launch.py')


def load_carry():
    return _load('qorqbot_update_carry', Path(__file__).resolve().parent / 'update_carry.py')


STEP_LABELS = {
    'stop': 'Closing agent sessions', 'unpack': 'Unpacking the new version', 'check': 'Checking the package',
    'switch': 'Switching to the new version', 'setup': 'Setting up', 'backup': 'Backing up your data',
    'database': 'Updating the database', 'instructions': 'Updating agent instructions', 'agents': 'Updating agents',
    'verify': 'Checking that everything opens', 'start': 'Starting Qorqbot',
}


def _now():
    return datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


class Progress:
    """Step states: written to `path` as JSON when given, else printed once per step."""

    def __init__(self, launcher=None, path=None, before=None, version=None):
        self.launcher, self.path = launcher, path
        self.value = {'format': 1, 'from': before, 'version': version, 'state': 'running', 'message': None,
                      'started_at': _now(), 'finished_at': None,
                      'steps': [{'id': name, 'state': 'pending'} for name in STEP_LABELS]}
        self.printed = set()
        self.reason = None
        self.current = None

    def write(self):
        if self.path:
            self.launcher.save_json(self.path, self.value)

    def __call__(self, step, state):
        next(row for row in self.value['steps'] if row['id'] == step)['state'] = state
        if state == 'running':
            self.current = step
        elif self.current == step:
            self.current = None
        if not self.path and step not in self.printed and state in ('running', 'skipped'):
            print(STEP_LABELS[step] + (' (not needed)' if state == 'skipped' else ''), flush=True)
            self.printed.add(step)
        self.write()


@contextmanager
def _reason(progress, text, *errors):
    """What the progress page says when the block fails with one of `errors`."""
    try:
        yield
    except errors:
        progress.reason = text
        raise


def _processes(runtime):
    root = runtime.parent
    available = root / 'runtime' if (root / 'runtime').exists() else root / '.previous-runtime'
    return load_launcher(available).installation_processes(root)


def unpack(archive, stage):
    """Extract a package (path or open stream) that holds no instance data or unexpected files."""
    source = {'fileobj': archive} if hasattr(archive, 'read') else {'name': archive}
    public = {'qorqbot', 'README.txt', 'LICENSE', 'LICENSE-SCOPE.md', 'RELEASE-LICENSES.json', 'LICENSES',
              'LICENSES/Apache-2.0.txt'}
    with tarfile.open(mode='r:gz', **source) as tar:
        members = tar.getmembers()
        if len(members) > 150000 or sum(m.size for m in members) > 8 * 1024 ** 3:
            raise ValueError('Package exceeds the extraction bounds')
        names = set()
        for member in members:
            path = Path(member.name)
            if path.is_absolute() or '..' in path.parts or not path.parts or path.parts[0] != 'qorqbot':
                raise ValueError('Package contains an unsafe path')
            if member.name in names:
                raise ValueError('Package contains duplicate paths')
            names.add(member.name)
            if len(path.parts) > 1 and path.parts[1] != 'runtime' and str(Path(*path.parts[1:])) not in public:
                raise ValueError('Update package contains instance or unexpected files')
            if member.isdev() or member.isfifo():
                raise ValueError('Package contains a special file')
        tar.extractall(stage, filter='data')


def _retain_completed(root, launcher):
    journal = root / '.run/update.json'
    if not journal.exists():
        return
    if launcher.read_json(journal).get('phase') not in FINISHED:
        raise ValueError('An interrupted update remains. Run ./qorqbot update --recover first')
    archive = root / '.updates' / uuid.uuid4().hex
    archive.mkdir(parents=True)
    for name in ('.previous-runtime', '.update-staging'):
        if (root / name).exists():
            (root / name).rename(archive / name.lstrip('.'))
    journal.rename(archive / 'update.json')


def prune_completed(root, launcher):
    """Keep the two newest finished update records under .updates."""
    folder = root / '.updates'
    if not folder.exists():
        return
    records = []
    for path in folder.iterdir():
        if not path.is_dir() or len(path.name) != 32 or set(path.name) - set('0123456789abcdef'):
            continue
        with suppress(OSError, ValueError, AttributeError):
            if launcher.read_json(path / 'update.json').get('phase') in FINISHED:
                records.append(path)
    for path in sorted(records, key=lambda item: item.stat().st_mtime_ns, reverse=True)[2:]:
        shutil.rmtree(path)


def require_supported_store(db, schema_target):
    """True when the store records extension tables; its identity is then left to the new runtime's admission check."""
    with closing(sqlite3.connect('file:' + quote(str(db)) + '?mode=ro', uri=True)) as connection:
        observed = connection.execute("SELECT name, version, digest FROM target_identity WHERE id='target'").fetchone()
        # qorqut.composition.extension_tables.RECORD_TABLE
        recorded = connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                                      ('extensiontables',)).fetchone() is not None
    if not recorded and list(observed or ()) != schema_target:
        raise ValueError('The existing database does not match the update’s supported schema')
    return recorded


def _file_sha(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def restore_runtime(root, launcher, record):
    runtime, previous, stage = root / 'runtime', root / '.previous-runtime', root / '.update-staging'
    old_launcher = stage / 'previous-launcher'
    if (not record.get('old_payload_sha256') or not old_launcher.is_file()
            or _file_sha(old_launcher) != record.get('old_launcher_sha256')):
        raise ValueError('Verified prior runtime/launcher recovery evidence is missing')
    if previous.exists():
        if _file_sha(previous / 'PAYLOAD.json') != record['old_payload_sha256']:
            raise ValueError('The prior runtime identity changed; recovery was refused')
    elif not runtime.exists() or _file_sha(runtime / 'PAYLOAD.json') != record['old_payload_sha256']:
        raise ValueError('The previous runtime is missing; no automatic recovery is safe')
    record['phase'] = 'restoring'
    launcher.save_json(root / '.run/update.json', record)
    if previous.exists():
        if runtime.exists():
            runtime.rename(stage / 'failed-runtime')
        previous.rename(runtime)
    shutil.copy2(old_launcher, root / '.qorqbot-new')
    (root / '.qorqbot-new').replace(root / 'qorqbot')
    record['phase'] = 'restored-before-start'
    launcher.save_json(root / '.run/update.json', record)


def _recover(root, launcher, carry):
    """Restore only a runtime whose replacement was never admitted to start."""
    journal = root / '.run/update.json'
    if not journal.exists():
        raise ValueError('There is no recorded update to recover')
    record = launcher.read_json(journal)
    if record.get('phase') in FINISHED:
        _retain_completed(root, launcher)
        print('Completed update records retained in .updates. Qorqbot can start normally.')
        return
    if record.get('phase') not in {'prepared', 'switched', 'backed-up', 'carrying', 'restoring'}:
        raise ValueError('Unrecognized update recovery state; no files were changed')
    backed_up = record.get('phase') in {'backed-up', 'carrying'}
    if backed_up:
        carry.restore(root, record)
    restore_runtime(root, launcher, record)
    _retain_completed(root, launcher)
    if backed_up:
        print('The old version and your data are back as they were before the update. Start Qorqbot normally.')
    else:
        print('Previous runtime restored. Instance data was unchanged; start Qorqbot normally.')


STATUS_PAGE = '''<!doctype html>
<html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Qorqbot is updating</title><style>body{font:16px system-ui;margin:3em auto;max-width:38em;padding:0 1em;
color:#222}li{padding:.35em 0}li[data-state=done],li[data-state=skipped]{color:#41734b}</style>
<h1>Qorqbot is updating</h1><p>Please keep this page open.</p><ol id="steps"></ol>
<script>
const labels = LABELS;
let failures = 0;
async function refresh() {
  try {
    const response = await fetch('/api/root/app-update', {cache:'no-store'});
    if (!response.ok) throw new Error('unavailable');
    const result = await response.json();
    if (result.data?.phase !== 'installing') { location.assign('/'); return; }
    failures = 0;
    const list = document.getElementById('steps');
    list.replaceChildren(...result.data.install.steps.map(step => {
      const row = document.createElement('li'); row.dataset.state = step.state;
      row.textContent = (labels[step.id] || '') + (step.state === 'done' ? ' ✓' :
        step.state === 'skipped' ? ' (not needed)' : step.state === 'failed' ? ' — stopped' : '');
      return row;
    }));
  } catch (_) { if (++failures >= 3) { location.assign('/'); return; } }
  setTimeout(refresh, 1000);
}
refresh();
</script></html>'''.replace('LABELS', json.dumps(STEP_LABELS))


def status_server(port, progress):
    """Stand in for the service on `port` during an update; returns (server, thread)."""
    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def answer(self, status, body=b'', content_type='text/plain; charset=utf-8', no_store=False):
            self.send_response(status)
            self.send_header('Content-Type', content_type)
            self.send_header('Content-Length', str(len(body)))
            if no_store:
                self.send_header('Cache-Control', 'no-store')
            self.end_headers()
            if self.command != 'HEAD':
                self.wfile.write(body)

        def host_allowed(self):
            if self.headers.get('Host') in (f'127.0.0.1:{port}', f'localhost:{port}'):
                return True
            self.answer(403)
            return False

        def do_GET(self):
            if not self.host_allowed():
                return
            path = urlsplit(self.path).path
            if path == '/api/root/app-update':
                body = {'status': 'ok', 'data': {'supported': True, 'phase': 'installing', 'install': progress.value}}
                self.answer(200, json.dumps(body).encode(), 'application/json', True)
            elif path in ('/health/live', '/health/ready'):
                self.answer(503)
            elif path.startswith('/api/'):
                body = {'status': 'error',
                        'error': {'code': 'updating', 'message': 'Qorqbot is updating.', 'retryable': True}}
                self.answer(503, json.dumps(body).encode(), 'application/json')
            else:
                self.answer(200, STATUS_PAGE.encode(), 'text/html; charset=utf-8')

        def other_method(self):
            if self.host_allowed():
                self.answer(503)

        def __getattr__(self, name):
            if name.startswith('do_'):
                return self.other_method
            raise AttributeError(name)

    deadline = time.monotonic() + 10  # the service may still be releasing the port
    while True:
        try:
            server = http.server.ThreadingHTTPServer(('127.0.0.1', port), Handler)
            break
        except OSError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(.1)
    thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': .1}, daemon=True)
    thread.start()
    return server, thread


def _hand_over(root, port=None):
    """Exec ./qorqbot start; does not return."""
    if port is None:
        with suppress(OSError):
            saved = (root / '.run/port').read_text().strip()
            if saved.isdigit() and 1024 <= int(saved) <= 65535:
                port = int(saved)
    command = str(root / 'qorqbot')
    argv = [command, 'start', *(['--port', str(port)] if port is not None else []), '--no-open']
    sys.stdout.flush()
    sys.stderr.flush()
    os.execv(command, argv)


def _apply_request(root, launcher):
    run_dir = root / '.run'
    request = launcher.read_update_request(root)
    if request is None:
        print('Qorqbot update: No valid update request was found.', file=sys.stderr)
        _hand_over(root)
        return 0
    (run_dir / 'update-request.json').replace(run_dir / 'update-request.taken.json')
    state = run_dir / 'app.json'
    launcher.save_json(state, {'pid': os.getpid(), 'identity': launcher.identity(os.getpid()),
                               'url': f"http://127.0.0.1:{request['port']}", 'terminal': sys.stdin.isatty()})
    stopped = False

    def stop(signum, frame):
        nonlocal stopped
        stopped = True

    handlers = {number: signal.signal(number, stop) for number in (signal.SIGTERM, signal.SIGINT)}
    before = launcher.read_json(root / 'runtime/PAYLOAD.json').get('version')
    progress = Progress(launcher, run_dir / 'update-progress.json', before, request['version'])
    server = None
    interrupted = False
    try:
        try:
            server, thread = status_server(request['port'], progress)
            progress.write()
            main([request['archive'], '--sha256', request['sha256']], progress=progress)
        except Exception:
            journal = run_dir / 'update.json'
            if journal.exists():
                try:
                    interrupted = launcher.read_json(journal).get('phase') not in FINISHED
                except (OSError, ValueError, AttributeError):
                    interrupted = True
            steps = progress.value['steps']
            failed = next((s for s in steps if s['id'] == progress.current and s['state'] == 'running'), None)
            # A step the data carry already marked failed is the stopped one; later steps never ran.
            if failed is None and not any(s['state'] == 'failed' for s in steps):
                failed = next((s for s in steps if s['state'] == 'pending'), None)
            if failed is not None:
                progress(failed['id'], 'failed')
            if interrupted:
                message = ('The update was interrupted. Qorqbot cannot start until it is repaired. '
                           'Run ./qorqbot update --recover in the Qorqbot folder.')
            else:
                reason = progress.reason or 'The update stopped unexpectedly.'
                message = reason + f' Qorqbot {before} is running unchanged.'
            progress.value.update(state='failed', message=message, finished_at=_now())
        else:
            progress.value.update(state='done', finished_at=_now())
        progress('start', 'skipped' if stopped or interrupted else 'done')
        progress.write()
    finally:
        if server is not None:
            server.shutdown()
            server.server_close()
            thread.join()
        state.unlink(missing_ok=True)
        for number, handler in handlers.items():
            signal.signal(number, handler)
    if interrupted:
        return 1
    if not stopped:
        _hand_over(root, request['port'])
    return 0


@contextmanager
def _locks(root):
    """Hold the folder's app lock and the instance lifetime lock; yields the latter's stream."""
    root.joinpath('.run').mkdir(mode=0o700, exist_ok=True)
    with (root / '.run/app.lock').open('a') as app_lock:
        _take_lock(app_lock)
        with (root / 'instance/operations/.runtime/instance-lifetime.lock').open('a') as instance_lock:
            _take_lock(instance_lock)
            yield instance_lock


def _switch(root, launcher, carry, progress, instance_lock, env, record, recorded):
    """Everything after runtime/ was moved aside; the caller restores on failure."""
    runtime, instance, journal = root / 'runtime', root / 'instance', root / '.run/update.json'

    def save(value):
        launcher.save_json(journal, value)

    (root / '.update-staging/qorqbot/runtime').rename(runtime)
    record['phase'] = 'switched'
    save(record)
    progress('switch', 'done')
    progress('setup', 'running')
    # A separate interpreter runs the new launcher; its environment must be created at the final path.
    launch = ('import importlib.util,pathlib,sys;'
              'root=pathlib.Path(sys.argv[1]);'
              'spec=importlib.util.spec_from_file_location("setup",root/"runtime/launch.py");'
              'm=importlib.util.module_from_spec(spec);spec.loader.exec_module(m);'
              'env=m.environment(root,root/"runtime/setup-state");')
    setup = launch + 'm.prepare(root,env);m.initialize_check(root,env)'
    with _reason(progress, 'The new version could not be set up.', OSError, subprocess.SubprocessError):
        subprocess.run([sys.executable, '-I', '-B', '-c', setup, root], env=env, cwd=root, check=True)
    progress('setup', 'done')
    try:
        carry.backup(root, env, record, save, progress)
        subprocess.run([sys.executable, '-I', '-B', '-c', launch + 'm.migrate_instance(root,env)', root],
                       env=env, cwd=root, check=True)
        carried = carry.run(root, env, record, save, progress, instance_lock)
    except ValueError as error:
        progress.reason = str(error)
        raise
    if not carried:
        for step in ('database', 'instructions', 'agents'):
            progress(step, 'skipped')
    progress('verify', 'running')
    with _reason(progress, 'The final checks did not pass.', OSError, subprocess.SubprocessError):
        subprocess.run([runtime / 'venv/bin/python', '-I', '-B', '-m', 'qorqut.bootstrap.native_update_check',
                        '--prepared-root', runtime, '--instance-root', instance,
                        *(['--recorded-store'] if recorded else [])], env=env, cwd=root, check=True)
    progress('verify', 'done')
    shutil.copy2(root / '.update-staging/qorqbot/qorqbot', root / '.qorqbot-new')
    (root / '.qorqbot-new').replace(root / 'qorqbot')
    save({**record, 'phase': 'complete'})


def _install(root, launcher, carry, archive, digest, progress, instance_lock):
    runtime, instance = root / 'runtime', root / 'instance'
    stage, previous = root / '.update-staging', root / '.previous-runtime'
    journal = root / '.run/update.json'
    progress('stop', 'running')
    _retain_completed(root, launcher)
    if stage.exists() or previous.exists():
        raise ValueError('Unrecorded update files remain; inspect them before another update')
    launcher.require_completed_extension_installs(runtime)
    env = launcher.environment(root, instance / 'home')
    with _reason(progress, 'Close the agents running in terminals, then try again.', ValueError):
        launcher.require_no_terminal_agents(root, env)
    with _reason(progress, 'The running agents could not be closed.', ValueError):
        launcher.stop_managed_hosts(root, env)
    launcher.stop_agent_browsers(root)
    if _processes(runtime):
        progress.reason = 'Close the remaining Qorqbot processes, then try again.'
        raise ValueError('Stop this installation’s remaining agents, browsers and helper processes before updating')
    config = launcher.read_json(instance / 'config/extensions.json')
    # Old factories are accepted: the update, or else the new launcher's first start, carries them over.
    supported = {'qorqut_google_calendar.extension:create', launcher.TREG_FACTORY, launcher.OPENROUTER_FACTORY,
                 launcher.WHATSAPP_FACTORY, launcher.TELEGRAM_FACTORY, launcher.GOOGLE_FACTORY, launcher.SLACK_FACTORY,
                 launcher.FASTMAIL_FACTORY}
    if any(item.get('factory') not in supported for item in config.get('extensions', ())):
        progress.reason = 'The selected extensions cannot be updated with this package.'
        raise ValueError('Selected optional extensions need a compatible update bundle; this bundle supports '
                         'core, the bundled calendar provider, the treg extension or the entry an installation '
                         'made before it, the bundled OpenRouter extension, the WhatsApp extension or the entry '
                         'an installation made before it, the bundled Google connection, the bundled Slack '
                         'connector, the Telegram extension or the entry an installation made before it, and the '
                         'Fastmail extension or the entry an installation made before it')
    progress('stop', 'done')
    stage.mkdir(mode=0o700)
    try:
        progress('unpack', 'running')
        unpack(archive, stage)
        progress('unpack', 'done')
        progress('check', 'running')
        try:
            new = launcher.verify(stage / 'qorqbot/runtime')
        except RuntimeError as error:
            if str(error).startswith(('Package checksum failed:', 'Missing package file:')):
                progress.reason = 'The download did not pass its check.'
            raise
        old = launcher.read_json(runtime / 'PAYLOAD.json')
        if new.get('platform', 'ubuntu24-x86_64') != old.get('platform', 'ubuntu24-x86_64'):
            progress.reason = 'This update is for a different operating system or computer.'
            raise ValueError('The update targets a different operating system or CPU')
        with _reason(progress, 'The existing data does not match this version of Qorqbot.',
                     ValueError, sqlite3.DatabaseError):
            recorded = require_supported_store(instance / 'operations/.runtime/operations.sqlite3',
                                               old.get('schema_target'))
        progress('check', 'done')
        shutil.copy2(root / 'qorqbot', stage / 'previous-launcher')
        record = {'format': 1, 'phase': 'prepared', 'archive_sha256': digest,
                  'before': old.get('version'), 'after': new.get('version'),
                  'old_payload_sha256': _file_sha(runtime / 'PAYLOAD.json'),
                  'old_launcher_sha256': _file_sha(stage / 'previous-launcher')}
        launcher.save_json(journal, record)
        progress('switch', 'running')
        runtime.rename(previous)
        try:
            _switch(root, launcher, carry, progress, instance_lock, env, record, recorded)
        except BaseException as error:
            if not isinstance(error, carry.RestoreFailed):
                if record.get('phase') in {'backed-up', 'carrying'}:
                    carry.restore(root, record)
                restore_runtime(root, launcher, record)
            raise
        with suppress(OSError):
            prune_completed(root, launcher)
        if not progress.path:
            progress('start', 'running')
            progress('start', 'done')
            print('Update installed. Your instance data was preserved. Start Qorqbot normally.')
            print('Previous runtime and update record are retained for inspection.')
    except BaseException:
        if not journal.exists():  # nothing was switched yet
            shutil.rmtree(stage)
        raise


def main(argv=None, *, progress=None):
    parser = argparse.ArgumentParser(description='Update Qorqbot from a checked local archive.')
    parser.add_argument('archive', type=Path, nargs='?')
    parser.add_argument('--sha256')
    parser.add_argument('--recover', action='store_true')
    parser.add_argument('--apply-request', action='store_true')
    args = parser.parse_args(argv)
    root = Path(__file__).resolve().parent.parent
    runtime, previous = root / 'runtime', root / '.previous-runtime'
    launcher = load_launcher(runtime if runtime.exists() else previous)
    carry = load_carry()
    progress = progress or Progress()
    os.umask(0o077)
    if args.apply_request:
        if args.archive or args.sha256 or args.recover:
            parser.error('--apply-request takes no other arguments')
        return _apply_request(root, launcher)
    if args.recover:
        if args.archive or args.sha256:
            parser.error('--recover takes no archive or checksum')
        with _locks(root):
            if _processes(runtime) or _processes(previous):
                raise ValueError('Stop this installation’s remaining processes before recovery')
            _recover(root, launcher, carry)
        return 0
    if not args.archive or not args.sha256:
        parser.error('An archive and --sha256 are required')
    with args.archive.open('rb') as archive:
        digest = hashlib.file_digest(archive, 'sha256').hexdigest()
        archive.seek(0)
        if digest != args.sha256.lower():
            progress('check', 'running')
            progress.reason = 'The download did not pass its check.'
            raise ValueError('Update archive checksum mismatch')
        with _locks(root) as instance_lock:
            _install(root, launcher, carry, archive, digest, progress, instance_lock)
    return 0


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        print('Qorqbot update: ' + str(error), file=sys.stderr)
        raise SystemExit(1)
