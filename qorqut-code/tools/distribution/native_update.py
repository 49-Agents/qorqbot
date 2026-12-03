#!/usr/bin/env python3
"""Update a native folder from a checked local archive."""
import argparse
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import importlib.util
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import uuid
from urllib.parse import quote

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
    if record.get('phase') not in {'prepared', 'switched', 'carrying', 'restoring'}:
        raise ValueError('Unrecognized update recovery state; no files were changed')
    if record.get('phase') == 'carrying':
        carry.restore(root, record)
    restore_runtime(root, launcher, record)
    retain_completed(root, launcher)
    print('Previous runtime restored. Instance data was unchanged; start Qorqbot normally.')


def main(argv=None, *, progress=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('archive', type=Path, nargs='?')
    parser.add_argument('--sha256')
    parser.add_argument('--recover', action='store_true')
    args = parser.parse_args(argv)
    root = Path(__file__).resolve().parent.parent
    runtime, instance = root / 'runtime', root / 'instance'
    launcher = load_launcher(runtime if runtime.exists() else root / '.previous-runtime')
    carry = load_carry()
    progress = progress or Progress()
    os.umask(0o077)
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
            progress.reason = 'Close the agents running in terminals, then try again.'
            launcher.require_no_terminal_agents(root, env)
            progress.reason = None
            launcher.stop_managed_hosts(root, env)
            launcher.stop_agent_browsers(root)
            progress.reason = 'Close the remaining Qorqbot processes, then try again.'
            if runtime_processes(runtime):
                raise ValueError('Stop this installation’s remaining agents, browsers and helper processes before updating')
            progress.reason = None
            config = launcher.read_json(instance / 'config/extensions.json')
            # The old treg factory is accepted here on purpose: an installation that still selects it is carried over by
            # the new launcher's first start, which takes it out of this list.
            bundled = {'qorqut_google_calendar.extension:create', launcher.TREG_FACTORY, launcher.OPENROUTER_FACTORY,
                       launcher.WHATSAPP_FACTORY, launcher.GOOGLE_FACTORY, launcher.SLACK_FACTORY}
            progress.reason = 'The selected extensions cannot be updated with this package.'
            if any(item.get('factory') not in bundled for item in config.get('extensions', ())):
                raise ValueError('Selected optional extensions need a compatible update bundle; this bundle supports '
                                 'core, the bundled calendar provider, the treg extension or the entry an installation '
                                 'made before it, the bundled OpenRouter extension, the bundled WhatsApp connector, '
                                 'the bundled Google connection and the bundled Slack connector')
            progress.reason = None
            progress('stop', 'done')
            stage.mkdir(mode=0o700)
            try:
                progress('unpack', 'running')
                unpack(archive_stream, stage)
                archive_stream.close()
                progress('unpack', 'done')
                progress('check', 'running')
                new_runtime = stage / 'qorqbot/runtime'
                new = launcher.verify(new_runtime)
                old = launcher.read_json(runtime / 'PAYLOAD.json')
                progress.reason = 'This update is for a different operating system or computer.'
                if new.get('platform', 'ubuntu24-x86_64') != old.get('platform', 'ubuntu24-x86_64'):
                    raise ValueError('The update targets a different operating system or CPU')
                progress.reason = 'The existing data does not match this version of Qorqbot.'
                recorded = require_supported_store(instance / 'operations/.runtime/operations.sqlite3', old.get('schema_target'))
                progress.reason = None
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
                    progress.reason = 'The new version could not be set up.'
                    # The environment must be created at its final absolute path.
                    setup = ('import importlib.util,pathlib,sys;'
                             'root=pathlib.Path(sys.argv[1]);'
                             'spec=importlib.util.spec_from_file_location("setup",root/"runtime/launch.py");'
                             'm=importlib.util.module_from_spec(spec);spec.loader.exec_module(m);'
                             'env=m.environment(root,root/"runtime/setup-state");'
                             'm.prepare(root,env);m.initialize(root,env)')
                    subprocess.run([sys.executable, '-I', '-B', '-c', setup, root],
                                   env=env, cwd=root, check=True)
                    progress('setup', 'done')
                    progress.reason = None
                    try:
                        carried = carry.run(root, env, record, lambda value: launcher.save_json(journal, value),
                                            progress, instance_lock)
                    except ValueError as error:
                        progress.reason = str(error)
                        if progress.current is None:
                            progress.current = 'backup'
                        raise
                    if not carried:
                        for step in ('backup', 'database', 'instructions', 'agents'):
                            progress(step, 'skipped')
                    progress('verify', 'running')
                    progress.reason = 'The final checks did not pass.'
                    subprocess.run([runtime / 'venv/bin/python', '-I', '-B', '-m', 'qorqut.bootstrap.native_update_check',
                                    '--prepared-root', runtime, '--instance-root', instance,
                                    *(['--recorded-store'] if recorded else [])], env=env, cwd=root, check=True)
                    progress('verify', 'done')
                    progress.reason = None
                    shutil.copy2(stage / 'qorqbot/qorqbot', root / '.qorqbot-new')
                    (root / '.qorqbot-new').replace(root / 'qorqbot')
                    record['phase'] = 'complete'
                    launcher.save_json(journal, record)
                except BaseException as error:
                    if isinstance(error, carry.RestoreFailed):
                        raise
                    if record.get('phase') == 'carrying':
                        carry.restore(root, record)
                    restore_runtime(root, launcher, record)
                    raise
                prune_completed(root, launcher)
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


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        print('Qorqbot update: ' + str(error), file=sys.stderr)
        raise SystemExit(1)
