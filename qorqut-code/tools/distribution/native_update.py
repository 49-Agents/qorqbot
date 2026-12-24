#!/usr/bin/env python3
"""Update a native folder using the updater in its installed runtime.

The caller supplies an archive and its SHA-256, or the launcher passes a request.
The updater replaces runtime/ and the qorqbot launcher. It asks update_carry.py
to plan and back up instance data, then update it when needed, and asks the new
runtime to perform setup and the final admission check. The journal moves from
prepared to switched, backed-up, optionally carrying, then complete; recovery
uses restoring and restored-before-start.

Updaters installed from version 1.7.0 or earlier still call full initialization before admission.

It never downloads a package or starts Qorqbot in manual mode. It does not roll
back an update after the new version has started.
"""
import argparse
from contextlib import closing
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
except ImportError:             # Windows has no fcntl; take_lock uses the installed layer's lock there
    fcntl = None


def take_lock(stream):
    """Hold the file's exclusive lock without waiting; a holder already there raises ``BlockingIOError``."""
    if fcntl is None:
        from qorqut_system import locks
        locks.acquire(stream, exclusive=True, wait=False)
    else:
        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)


def load_launcher(runtime):
    spec = importlib.util.spec_from_file_location('qorqbot_launcher', runtime / 'launch.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def load_carry():
    spec = importlib.util.spec_from_file_location('qorqbot_update_carry', Path(__file__).resolve().parent / 'update_carry.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


STEP_LABELS = {
    'stop': 'Closing agent sessions', 'unpack': 'Unpacking the new version', 'check': 'Checking the package',
    'switch': 'Switching to the new version', 'setup': 'Setting up', 'backup': 'Backing up your data',
    'database': 'Updating the database', 'instructions': 'Updating agent instructions', 'agents': 'Updating agents',
    'verify': 'Checking that everything opens', 'start': 'Starting Qorqbot',
}


def now():
    return datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


class Progress:
    def __init__(self, launcher=None, path=None, before=None, version=None):
        self.launcher, self.path = launcher, path
        self.value = {'format': 1, 'from': before, 'version': version, 'state': 'running', 'message': None,
                      'started_at': now(), 'finished_at': None,
                      'steps': [{'id': name, 'state': 'pending'} for name in STEP_LABELS]}
        self.printed = set()
        self.reason = None
        self.current = None

    def write(self):
        if self.path:
            self.launcher.save_json(self.path, self.value)

    def __call__(self, step, state):
        row = next(row for row in self.value['steps'] if row['id'] == step)
        row['state'] = state
        if state == 'running':
            self.current = step
        elif self.current == step:
            self.current = None
        if not self.path and step not in self.printed and state in ('running', 'skipped'):
            print(STEP_LABELS[step] + (' (not needed)' if state == 'skipped' else ''), flush=True)
            self.printed.add(step)
        self.write()


def runtime_processes(runtime):
    root = runtime.parent
    available = root / 'runtime' if (root / 'runtime').exists() else root / '.previous-runtime'
    return load_launcher(available).installation_processes(root)


def unpack(archive, stage):
    """Accept only a fresh package, never instance data or files outside its runtime."""
    kwargs = {'fileobj': archive} if hasattr(archive, 'read') else {'name': archive}
    with tarfile.open(mode='r:gz', **kwargs) as tar:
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
            public_files = {'qorqbot', 'README.txt', 'LICENSE', 'LICENSE-SCOPE.md',
                            'RELEASE-LICENSES.json', 'LICENSES', 'LICENSES/Apache-2.0.txt'}
            if len(path.parts) > 1 and path.parts[1] != 'runtime' and str(Path(*path.parts[1:])) not in public_files:
                raise ValueError('Update package contains instance or unexpected files')
            if member.isdev() or member.isfifo():
                raise ValueError('Package contains a special file')
        tar.extractall(stage, filter='data')


def retain_completed(root, launcher):
    journal = root / '.run/update.json'
    if not journal.exists():
        return
    record = launcher.read_json(journal)
    if record.get('phase') not in {'complete', 'restored-before-start'}:
        raise ValueError('An interrupted update remains. Run ./qorqbot update --recover first')
    archive = root / '.updates' / uuid.uuid4().hex
    archive.mkdir(parents=True)
    for name in ('.previous-runtime', '.update-staging'):
        if (root / name).exists():
            (root / name).rename(archive / name.lstrip('.'))
    journal.rename(archive / 'update.json')


def prune_completed(root, launcher):
    folder = root / '.updates'
    if not folder.exists():
        return
    records = []
    for path in folder.iterdir():
        if not path.is_dir() or len(path.name) != 32 or any(char not in '0123456789abcdef' for char in path.name):
            continue
        try:
            record = launcher.read_json(path / 'update.json')
            if record.get('phase') in {'complete', 'restored-before-start'}:
                records.append(path)
        except (OSError, ValueError, AttributeError):
            continue
    for path in sorted(records, key=lambda item: item.stat().st_mtime_ns, reverse=True)[2:]:
        shutil.rmtree(path)


# The store's record of the tables extensions made (``qorqut.composition.extension_tables.RECORD_TABLE``). This file
# runs from the installed runtime with the system Python, so it names the table instead of importing it.
RECORD_TABLE = 'extensiontables'


def require_supported_store(db, schema_target):
    """Judge the instance's store before the switch; True when it holds the record of extension tables.

    A store without the record must carry exactly the installed core-only identity, as before the record existed. A
    store with the record carries an identity that also covers its recorded tables, so the raw comparison cannot judge
    it: the new runtime's admission check (``native_update_check --recorded-store``) opens it read-only with the
    instance's selection and the record, and its refusal restores the previous runtime."""
    with closing(sqlite3.connect('file:' + quote(str(db)) + '?mode=ro', uri=True)) as connection:
        observed = connection.execute("SELECT name, version, digest FROM target_identity WHERE id='target'").fetchone()
        recorded = connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                                      (RECORD_TABLE,)).fetchone() is not None
    if not recorded and list(observed or ()) != schema_target:
        raise ValueError('The existing database does not match the update’s supported schema')
    return recorded


def file_sha(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def restore_runtime(root, launcher, record):
    runtime, previous, stage = root / 'runtime', root / '.previous-runtime', root / '.update-staging'
    old_launcher = stage / 'previous-launcher'
    if (not record.get('old_payload_sha256') or not old_launcher.is_file()
            or file_sha(old_launcher) != record.get('old_launcher_sha256')):
        raise ValueError('Verified prior runtime/launcher recovery evidence is missing')
    if previous.exists() and file_sha(previous / 'PAYLOAD.json') != record['old_payload_sha256']:
        raise ValueError('The prior runtime identity changed; recovery was refused')
    if not previous.exists() and (not runtime.exists() or file_sha(runtime / 'PAYLOAD.json') != record['old_payload_sha256']):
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


def recover(root, launcher, carry):
    """Restore only a runtime whose replacement has never been admitted to start."""
    journal = root / '.run/update.json'
    if not journal.exists():
        raise ValueError('There is no recorded update to recover')
    record = launcher.read_json(journal)
    if record.get('phase') in {'complete', 'restored-before-start'}:
        retain_completed(root, launcher)
        print('Completed update records retained in .updates. Qorqbot can start normally.')
        return
    if record.get('phase') not in {'prepared', 'switched', 'backed-up', 'carrying', 'restoring'}:
        raise ValueError('Unrecognized update recovery state; no files were changed')
    backed_up = record.get('phase') in {'backed-up', 'carrying'}
    if backed_up:
        carry.restore(root, record)
    restore_runtime(root, launcher, record)
    retain_completed(root, launcher)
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
            if self.headers.get('Host') not in (f'127.0.0.1:{port}', f'localhost:{port}'):
                self.answer(403)
                return False
            return True

        def do_GET(self):
            if not self.host_allowed():
                return
            path = urlsplit(self.path).path
            if path == '/api/root/app-update':
                body = json.dumps({'status': 'ok', 'data': {'supported': True, 'phase': 'installing',
                                                          'install': progress.value}}).encode()
                self.answer(200, body, 'application/json', True)
            elif path in ('/health/live', '/health/ready'):
                self.answer(503)
            elif path.startswith('/api/'):
                body = json.dumps({'status': 'error', 'error': {'code': 'updating',
                         'message': 'Qorqbot is updating.', 'retryable': True}}).encode()
                self.answer(503, body, 'application/json')
            else:
                self.answer(200, STATUS_PAGE.encode(), 'text/html; charset=utf-8')

        def other_method(self):
            if self.host_allowed():
                self.answer(503)

        def __getattr__(self, name):
            if name.startswith('do_'):
                return self.other_method
            raise AttributeError(name)

    deadline = time.monotonic() + 10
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


def handover_start(root, port=None):
    if port is None:
        try:
            saved = (root / '.run/port').read_text().strip()
            if saved.isdigit() and 1024 <= int(saved) <= 65535:
                port = int(saved)
        except OSError:
            pass
    command = str(root / 'qorqbot')
    argv = [command, 'start', *(['--port', str(port)] if port is not None else []), '--no-open']
    sys.stdout.flush()
    sys.stderr.flush()
    os.execv(command, argv)


def apply_request(root, launcher):
    run_dir = root / '.run'
    request = launcher.read_update_request(root)
    if request is None:
        print('Qorqbot update: No valid update request was found.', file=sys.stderr)
        handover_start(root)
        return 0
    (run_dir / 'update-request.json').replace(run_dir / 'update-request.taken.json')
    state = run_dir / 'app.json'
    launcher.save_json(state, {'pid': os.getpid(), 'identity': launcher.identity(os.getpid()),
                               'url': f"http://127.0.0.1:{request['port']}", 'terminal': sys.stdin.isatty()})
    stopped = False
    def stop(signum, frame):
        nonlocal stopped
        stopped = True
    previous_handlers = {sig: signal.signal(sig, stop) for sig in (signal.SIGTERM, signal.SIGINT)}
    before = launcher.read_json(root / 'runtime/PAYLOAD.json').get('version')
    progress = Progress(launcher, run_dir / 'update-progress.json', before, request['version'])
    server = thread = None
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
                    interrupted = launcher.read_json(journal).get('phase') not in ('complete', 'restored-before-start')
                except (OSError, ValueError, AttributeError):
                    interrupted = True
            running = next((step for step in progress.value['steps']
                            if step['id'] == progress.current and step['state'] == 'running'), None)
            # A step that already failed (the data carry marks its own) is the stopped step; later ones never ran.
            failed = running or (None if any(step['state'] == 'failed' for step in progress.value['steps'])
                                 else next((step for step in progress.value['steps'] if step['state'] == 'pending'), None))
            if failed is not None:
                progress(failed['id'], 'failed')
            if interrupted:
                message = ('The update was interrupted. Qorqbot cannot start until it is repaired. '
                           'Run ./qorqbot update --recover in the Qorqbot folder.')
            else:
                message = (progress.reason or 'The update stopped unexpectedly.') + f' Qorqbot {before} is running unchanged.'
            progress.value.update(state='failed', message=message, finished_at=now())
        else:
            progress.value.update(state='done', finished_at=now())
        if stopped or interrupted:
            progress('start', 'skipped')
        else:
            progress('start', 'done')
        progress.write()
    finally:
        if server is not None:
            server.shutdown()
            server.server_close()
            thread.join()
        state.unlink(missing_ok=True)
        for sig, handler in previous_handlers.items():
            signal.signal(sig, handler)
    if interrupted:
        return 1
    if stopped:
        return 0
    handover_start(root, request['port'])
    return 0


def main(argv=None, *, progress=None):
    parser = argparse.ArgumentParser(description='Update Qorqbot from a checked local archive.')
    parser.add_argument('archive', type=Path, nargs='?')
    parser.add_argument('--sha256')
    parser.add_argument('--recover', action='store_true')
    parser.add_argument('--apply-request', action='store_true')
    args = parser.parse_args(argv)
    root = Path(__file__).resolve().parent.parent
    runtime, instance = root / 'runtime', root / 'instance'
    launcher = load_launcher(runtime if runtime.exists() else root / '.previous-runtime')
    carry = load_carry()
    progress = progress or Progress()
    os.umask(0o077)
    if args.apply_request:
        if args.archive or args.sha256 or args.recover:
            parser.error('--apply-request takes no other arguments')
        return apply_request(root, launcher)
    archive_stream = None
    if args.recover:
        if args.archive or args.sha256:
            parser.error('--recover takes no archive or checksum')
    else:
        if not args.archive or not args.sha256:
            parser.error('An archive and --sha256 are required')
        archive_stream = args.archive.open('rb')
        actual = hashlib.file_digest(archive_stream, 'sha256').hexdigest()
        archive_stream.seek(0)
        if actual != args.sha256.lower():
            archive_stream.close()
            progress('check', 'running')
            progress.reason = 'The download did not pass its check.'
            raise ValueError('Update archive checksum mismatch')
    try:
        stage, previous = root / '.update-staging', root / '.previous-runtime'
        journal = root / '.run/update.json'
        root.joinpath('.run').mkdir(mode=0o700, exist_ok=True)
        with (root / '.run/app.lock').open('a') as app_lock:
            take_lock(app_lock)
            lifetime = instance / 'operations/.runtime/instance-lifetime.lock'
            with lifetime.open('a') as instance_lock:
                take_lock(instance_lock)
                if args.recover:
                    if runtime_processes(runtime) or runtime_processes(previous):
                        raise ValueError('Stop this installation’s remaining processes before recovery')
                    recover(root, launcher, carry)
                    return 0
                progress('stop', 'running')
                retain_completed(root, launcher)
                if stage.exists() or previous.exists():
                    raise ValueError('Unrecorded update files remain; inspect them before another update')
                launcher.require_completed_extension_installs(runtime)
                env = launcher.environment(root, instance / 'home')
                try:
                    launcher.require_no_terminal_agents(root, env)
                except ValueError:
                    progress.reason = 'Close the agents running in terminals, then try again.'
                    raise
                try:
                    launcher.stop_managed_hosts(root, env)
                except ValueError:
                    progress.reason = 'The running agents could not be closed.'
                    raise
                launcher.stop_agent_browsers(root)
                if runtime_processes(runtime):
                    progress.reason = 'Close the remaining Qorqbot processes, then try again.'
                    raise ValueError('Stop this installation’s remaining agents, browsers and helper processes before updating')
                config = launcher.read_json(instance / 'config/extensions.json')
                # The old factories of treg, OpenRouter, Slack, WhatsApp, Telegram, Google and Fastmail are accepted here on
                # purpose: an installation that still selects one is carried over by the update itself, once the instance is
                # saved, and otherwise by the new launcher's first start.
                bundled = {'qorqut_google_calendar.extension:create', launcher.TREG_FACTORY, launcher.OPENROUTER_FACTORY,
                           launcher.WHATSAPP_FACTORY, launcher.TELEGRAM_FACTORY, launcher.GOOGLE_FACTORY, launcher.SLACK_FACTORY,
                           launcher.FASTMAIL_FACTORY}
                if any(item.get('factory') not in bundled for item in config.get('extensions', ())):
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
                    unpack(archive_stream, stage)
                    archive_stream.close()
                    progress('unpack', 'done')
                    progress('check', 'running')
                    new_runtime = stage / 'qorqbot/runtime'
                    try:
                        new = launcher.verify(new_runtime)
                    except RuntimeError as error:
                        if str(error).startswith(('Package checksum failed:', 'Missing package file:')):
                            progress.reason = 'The download did not pass its check.'
                        raise
                    old = launcher.read_json(runtime / 'PAYLOAD.json')
                    if new.get('platform', 'ubuntu24-x86_64') != old.get('platform', 'ubuntu24-x86_64'):
                        progress.reason = 'This update is for a different operating system or computer.'
                        raise ValueError('The update targets a different operating system or CPU')
                    try:
                        recorded = require_supported_store(instance / 'operations/.runtime/operations.sqlite3', old.get('schema_target'))
                    except (ValueError, sqlite3.DatabaseError):
                        progress.reason = 'The existing data does not match this version of Qorqbot.'
                        raise
                    progress('check', 'done')
                    shutil.copy2(root / 'qorqbot', stage / 'previous-launcher')
                    record = {'format': 1, 'phase': 'prepared', 'archive_sha256': actual,
                              'before': old.get('version'), 'after': new.get('version'),
                              'old_payload_sha256': file_sha(runtime / 'PAYLOAD.json'),
                              'old_launcher_sha256': file_sha(stage / 'previous-launcher')}
                    launcher.save_json(journal, record)
                    progress('switch', 'running')
                    runtime.rename(previous)
                    try:
                        new_runtime.rename(runtime)
                        record['phase'] = 'switched'
                        launcher.save_json(journal, record)
                        progress('switch', 'done')
                        progress('setup', 'running')
                        # The environment must be created at its final absolute path.
                        launch = ('import importlib.util,pathlib,sys;'
                                  'root=pathlib.Path(sys.argv[1]);'
                                  'spec=importlib.util.spec_from_file_location("setup",root/"runtime/launch.py");'
                                  'm=importlib.util.module_from_spec(spec);spec.loader.exec_module(m);'
                                  'env=m.environment(root,root/"runtime/setup-state");')
                        setup = launch + 'm.prepare(root,env);m.initialize_check(root,env)'
                        try:
                            subprocess.run([sys.executable, '-I', '-B', '-c', setup, root],
                                           env=env, cwd=root, check=True)
                        except (OSError, subprocess.SubprocessError):
                            progress.reason = 'The new version could not be set up.'
                            raise
                        progress('setup', 'done')
                        progress.reason = None
                        try:
                            carry.backup(root, env, record, lambda value: launcher.save_json(journal, value), progress)
                            subprocess.run([sys.executable, '-I', '-B', '-c', launch + 'm.migrate_instance(root,env)', root],
                                           env=env, cwd=root, check=True)
                            carried = carry.run(root, env, record, lambda value: launcher.save_json(journal, value),
                                                progress, instance_lock)
                        except ValueError as error:
                            progress.reason = str(error)
                            raise
                        if not carried:
                            for step in ('database', 'instructions', 'agents'):
                                progress(step, 'skipped')
                        progress('verify', 'running')
                        try:
                            subprocess.run([runtime / 'venv/bin/python', '-I', '-B', '-m', 'qorqut.bootstrap.native_update_check',
                                            '--prepared-root', runtime, '--instance-root', instance,
                                            *(['--recorded-store'] if recorded else [])], env=env, cwd=root, check=True)
                        except (OSError, subprocess.SubprocessError):
                            progress.reason = 'The final checks did not pass.'
                            raise
                        progress('verify', 'done')
                        progress.reason = None
                        shutil.copy2(stage / 'qorqbot/qorqbot', root / '.qorqbot-new')
                        (root / '.qorqbot-new').replace(root / 'qorqbot')
                        completed = {**record, 'phase': 'complete'}
                        launcher.save_json(journal, completed)
                    except BaseException as error:
                        if isinstance(error, carry.RestoreFailed):
                            raise
                        if record.get('phase') in {'backed-up', 'carrying'}:
                            carry.restore(root, record)
                        restore_runtime(root, launcher, record)
                        raise
                    try:
                        prune_completed(root, launcher)
                    except OSError:
                        pass
                    if not progress.path:
                        progress('start', 'running')
                        progress('start', 'done')
                        print('Update installed. Your instance data was preserved. Start Qorqbot normally.')
                        print('Previous runtime and update record are retained for inspection.')
                except BaseException:
                    # Before a switch, discard only the newly extracted staging tree.
                    if not journal.exists():
                        shutil.rmtree(stage)
                    raise
        return 0
    finally:
        if archive_stream is not None:
            archive_stream.close()


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        print('Qorqbot update: ' + str(error), file=sys.stderr)
        raise SystemExit(1)
