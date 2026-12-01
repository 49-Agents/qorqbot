#!/usr/bin/env python3
"""Offline, same-schema updates of the native core folder; never replaces instance data.

The caller supplies a local archive and its separately verified SHA-256. There
is no feed or automatic download. Schema-changing and extension-bearing updates
require a qualified migration and are refused by this first updater.
"""
import argparse
from contextlib import closing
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


# The store's record of the tables extensions made (``qorqut.composition.extension_tables.RECORD_TABLE``). This file
# runs from the installed runtime with the system Python, so it names the table instead of importing it.
RECORD_TABLE = 'extensiontables'


def require_supported_store(db, schema_target):
    """Judge the instance's store before the switch; True when it holds the record of extension tables.

    A store without the record must carry exactly the update's core-only identity, as before the record existed. A
    store with the record carries an identity that also covers its recorded tables, so the raw comparison cannot judge
    it: the new runtime's admission check (``native_update_check --recorded-store``) opens it read-only with the
    instance's selection and the record, and its refusal restores the previous runtime. A new runtime whose check does
    not know that option refuses it, so a record is never admitted by a runtime that cannot read it. The payload
    ``schema_target`` equality, checked before this, still holds the core schema fixed."""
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


def recover(root, launcher):
    """Restore only a runtime whose replacement has never been admitted to start."""
    journal = root / '.run/update.json'
    if not journal.exists():
        raise ValueError('There is no recorded update to recover')
    record = launcher.read_json(journal)
    if record.get('phase') in {'complete', 'restored-before-start'}:
        retain_completed(root, launcher)
        print('Completed update records retained in .updates. Qorqbot can start normally.')
        return
    if record.get('phase') not in {'prepared', 'switched', 'restoring'}:
        raise ValueError('Unrecognized update recovery state; no files were changed')
    restore_runtime(root, launcher, record)
    retain_completed(root, launcher)
    print('Previous runtime restored. Instance data was unchanged; start Qorqbot normally.')


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('archive', type=Path, nargs='?')
    parser.add_argument('--sha256')
    parser.add_argument('--recover', action='store_true')
    args = parser.parse_args(argv)
    root = Path(__file__).resolve().parent.parent
    runtime, instance = root / 'runtime', root / 'instance'
    launcher = load_launcher(runtime if runtime.exists() else root / '.previous-runtime')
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
                recover(root, launcher)
                return 0
            retain_completed(root, launcher)
            if stage.exists() or previous.exists():
                raise ValueError('Unrecorded update files remain; inspect them before another update')
            launcher.require_completed_extension_installs(runtime)
            env = launcher.environment(root, instance / 'home')
            launcher.require_no_terminal_agents(root, env)
            launcher.stop_managed_hosts(root, env)
            launcher.stop_agent_browsers(root)
            if runtime_processes(runtime):
                raise ValueError('Stop this installation’s remaining agents, browsers and helper processes before updating')
            config = launcher.read_json(instance / 'config/extensions.json')
            # The old treg factory is accepted here on purpose: an installation that still selects it is carried over by
            # the new launcher's first start, which takes it out of this list.
            bundled = {'qorqut_google_calendar.extension:create', launcher.TREG_FACTORY, launcher.OPENROUTER_FACTORY,
                       launcher.WHATSAPP_FACTORY, launcher.GOOGLE_FACTORY, launcher.SLACK_FACTORY}
            if any(item.get('factory') not in bundled for item in config.get('extensions', ())):
                raise ValueError('Selected optional extensions need a compatible update bundle; this bundle supports '
                                 'core, the bundled calendar provider, the treg extension or the entry an installation '
                                 'made before it, the bundled OpenRouter extension, the bundled WhatsApp connector, '
                                 'the bundled Google connection and the bundled Slack connector')
            stage.mkdir(mode=0o700)
            try:
                unpack(archive_stream, stage)
                archive_stream.close()
                new_runtime = stage / 'qorqbot/runtime'
                new = launcher.verify(new_runtime)
                old = launcher.read_json(runtime / 'PAYLOAD.json')
                if new.get('platform', 'ubuntu24-x86_64') != old.get('platform', 'ubuntu24-x86_64'):
                    raise ValueError('The update targets a different operating system or CPU')
                if not new.get('schema_target') or new['schema_target'] != old.get('schema_target'):
                    raise ValueError('This update changes the database schema; a qualified migration is required')
                recorded = require_supported_store(instance / 'operations/.runtime/operations.sqlite3', new['schema_target'])
                shutil.copy2(root / 'qorqbot', stage / 'previous-launcher')
                record = {'format': 1, 'phase': 'prepared', 'archive_sha256': actual,
                          'before': old.get('version'), 'after': new.get('version'),
                          'old_payload_sha256': file_sha(runtime / 'PAYLOAD.json'),
                          'old_launcher_sha256': file_sha(stage / 'previous-launcher')}
                launcher.save_json(journal, record)
                runtime.rename(previous)
                try:
                    new_runtime.rename(runtime)
                    record['phase'] = 'switched'
                    launcher.save_json(journal, record)
                    # The environment must be created at its final absolute path.
                    setup = ('import importlib.util,pathlib,sys;'
                             'root=pathlib.Path(sys.argv[1]);'
                             'spec=importlib.util.spec_from_file_location("setup",root/"runtime/launch.py");'
                             'm=importlib.util.module_from_spec(spec);spec.loader.exec_module(m);'
                             'env=m.environment(root,root/"runtime/setup-state");'
                             'm.prepare(root,env);m.initialize(root,env)')
                    subprocess.run([sys.executable, '-I', '-B', '-c', setup, root],
                                   env=env, cwd=root, check=True)
                    subprocess.run([runtime / 'venv/bin/python', '-I', '-B', '-m', 'qorqut.bootstrap.native_update_check',
                                    '--prepared-root', runtime, '--instance-root', instance,
                                    *(['--recorded-store'] if recorded else [])], env=env, cwd=root, check=True)
                except BaseException:
                    # No new application was admitted and no data migration ran. Keep failed bytes for inspection.
                    restore_runtime(root, launcher, record)
                    raise
                shutil.copy2(stage / 'qorqbot/qorqbot', root / '.qorqbot-new')
                (root / '.qorqbot-new').replace(root / 'qorqbot')
                record['phase'] = 'complete'
                launcher.save_json(journal, record)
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
