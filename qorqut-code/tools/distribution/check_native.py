#!/usr/bin/env python3
"""Qualify a folder archive in Ubuntu 24.04 with user-installed system prerequisites.

Build/test tooling only. Docker is needed here, never in the customer download.
All records are synthetic; no account, service or existing instance is used.

With --previous-archive (an earlier release built with data carry) the run ends with the carry cases: a second
installation folder is set up from that release and updated to --archive with its records; an update is killed twice
during the carry (before it has changed saved data, and after) and recovered; a wrong checksum is refused. Both archives
must differ in version.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import time
import uuid

IMAGE = 'qorqbot-check-prerequisites:ubuntu24'
INSTALL = os.environ.get('QORQBOT_CHECK_ROOT', '/install/qorqbot')
# The second installation folder of the carry cases, as the container sees it (the host folder is output/install-carry).
CARRY = '/install-carry/qorqbot'
PREDATES_CARRY = 'The previous archive predates data carry; use a release built with it'


def keep_inner_logs(installation, report, case=''):
    """Copy the logs the application and set-up write inside the installation into the report.

    The report keeps only its own top-level files, and the container is removed afterwards, so a failure at start
    would otherwise leave nothing but "Details are in instance/logs/application.log". ``case`` names the carry case
    whose installation is copied, so no case overwrites another's logs.
    """
    for folder, prefix in ((installation / 'qorqbot/instance/logs', 'inner-'),
                           (installation / 'qorqbot/.run', 'inner-run-')):
        for path in sorted(folder.glob('*.log')):
            shutil.copyfile(path, report / (case + prefix + path.name))


def archive_payload(archive):
    """The PAYLOAD.json of a release archive, read without unpacking it."""
    with tarfile.open(archive) as package:
        try:
            member = package.extractfile('qorqbot/runtime/PAYLOAD.json')
        except KeyError:
            raise RuntimeError(f'{archive} has no qorqbot/runtime/PAYLOAD.json; it is not a release archive') from None
        return json.load(member)


def carry_pair(previous, candidate):
    """The versions of a previous and a candidate archive; a pair with the same version proves nothing and is refused."""
    old, new = archive_payload(previous)['version'], archive_payload(candidate)['version']
    if old == new:
        raise RuntimeError(f'The previous and the candidate archive both carry version {old}; '
                           'an update between the same version proves nothing. Use a previous release of another version.')
    return old, new


def installed_version(root):
    """The version of the runtime installed in an installation folder (its runtime/PAYLOAD.json)."""
    return json.loads((Path(root) / 'runtime/PAYLOAD.json').read_text())['version']


def journal_phase(root):
    """The phase the update journal of an installation folder is in now; None while it is absent or being replaced."""
    try:
        return json.loads((Path(root) / '.run/update.json').read_text()).get('phase')
    except (OSError, ValueError, AttributeError):
        return None


def changed_since_backup(root, backup):
    """Paths of the saved instance data that differ from the update's backup record: files whose bytes changed or are
    gone, files added inside a saved folder. After a killed update it shows what the carry had already changed."""
    root = Path(root)
    entries = json.loads((Path(backup) / 'BACKUP.json').read_text())['entries']
    known = {entry['path'] for entry in entries}
    changed = []
    for entry in entries:
        path = root / 'instance' / entry['path']
        if entry['type'] == 'file':
            try:
                same = (path.is_file() and not path.is_symlink()
                        and hashlib.file_digest(path.open('rb'), 'sha256').hexdigest() == entry['sha256'])
            except OSError:
                same = False
            if not same:
                changed.append(entry['path'])
        elif entry['type'] == 'absent' and os.path.lexists(path):
            changed.append(entry['path'])
        elif entry['type'] == 'directory' and path.is_dir():
            changed.extend(entry['path'] + '/' + child.name for child in sorted(path.iterdir())
                           if entry['path'] + '/' + child.name not in known)
    return changed


def wait_until_carrying(root, updater, seconds=300):
    """Poll the update journal of a running updater until it says ``carrying``; the phases seen so far are returned.

    The carry is skipped when nothing needs to change, so an update that ends or stays elsewhere fails here with the
    last journal phase it showed."""
    phases, deadline = [], time.monotonic() + seconds
    while True:
        phase = journal_phase(root)
        if phase and phase not in phases[-1:]:
            phases.append(phase)
        if phase == 'carrying':
            return phases
        if updater.poll() is not None or time.monotonic() >= deadline:
            raise RuntimeError(f'The update never reached the carrying phase; the last journal phase was {phases[-1] if phases else None!r} '
                               f'(updater exit code {updater.poll()}). The carry is skipped when nothing needs to change.')
        time.sleep(.02)


def wait_until_data_changes(root, updater, seconds=120):
    """Poll, after ``carrying``, until the saved instance data differs from the update's own backup record; return
    those paths and how long that took. Fails with the last journal phase when the data never changes."""
    backup, start = Path(root) / '.update-staging/carry-backup', time.monotonic()
    while True:
        changed = changed_since_backup(root, backup)
        if changed:
            return changed, round(time.monotonic() - start, 2)
        if updater.poll() is not None or time.monotonic() - start >= seconds:
            raise RuntimeError(f'The saved data did not change within {seconds} s of the carrying phase; the last journal phase was '
                               f'{journal_phase(root)!r} (updater exit code {updater.poll()}). Nothing was interrupted that matters.')
        time.sleep(.1)


def clear_folder(folder):
    """Empty an installation folder (the folder itself stays: the Linux check has it mounted into its container)."""
    for child in Path(folder).iterdir():
        if child.is_dir() and not child.is_symlink():
            shutil.rmtree(child)
        else:
            child.unlink()


def record_case(result, output, label, first, **facts):
    """End one carry case: its own log lists the steps it ran and what it saw, then its label joins the checks."""
    (output / (label + '.log')).write_text(json.dumps({'case': label, 'steps': result['checks'][first:], **facts}, indent=2) + '\n')
    result['checks'].append(label)


def load_launcher(root):
    import importlib.util
    spec = importlib.util.spec_from_file_location('launcher', root / 'runtime/launch.py')
    launcher = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(launcher)
    return launcher


def inside(phase):
    import sqlite3
    import urllib.error
    import urllib.request
    root, base = Path(INSTALL), os.environ.get('QORQBOT_CHECK_URL', 'http://127.0.0.1:1049')
    if phase == 'carry-check':
        # After a killed update: wait until the launcher counts no process of this installation (the killed updater's
        # helper ends by itself a few seconds later), because ``update --recover`` refuses while one remains.
        launcher, deadline = load_launcher(root), time.monotonic() + 60
        while launcher.installation_processes(root):
            if time.monotonic() >= deadline:
                raise AssertionError('Processes of this installation remain: ' + repr(launcher.installation_processes(root)))
            time.sleep(.5)
        print(json.dumps({'phase': phase, 'processes': 'none'}))
        return
    if phase == 'tools':
        import shutil
        launcher = load_launcher(root)
        env = launcher.environment(root, root / 'instance/home')
        assert not (root / 'runtime/native').exists()
        browser_tool = launcher.shipped_agent_browser(root)
        assert browser_tool == root / 'runtime/tools/agent-browser', browser_tool
        assert launcher.AGENT_BROWSER_VERSION in subprocess.run([browser_tool, '--version'], capture_output=True, text=True,
                                                                  check=True, timeout=60).stdout
        assert env.get('QORQUT_AGENT_BROWSER_EXECUTABLE') == str(browser_tool)
        for name, flag in (('git', '--version'),):
            path = shutil.which(name, path=env['PATH'])
            assert path and not Path(path).is_relative_to(root), name
            subprocess.run([path, flag], env=env, cwd=root, check=True, timeout=60)
        assert sys.version_info[:2] == (3, 12)
        assert not any(shutil.which(name, path=env['PATH']) for name in ('chrome', 'google-chrome', 'node', 'codex', 'claude'))
        missing = dict(env, PATH='/nonexistent')
        try:
            launcher.require_prerequisites(missing)
        except RuntimeError as error:
            assert 'Git is required' in str(error)
        else:
            raise AssertionError('Missing Git was not reported')
        whatsapp(root)
        return
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    def request(path, body=None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(base + path, data=data,
            headers={'Origin': base, 'Content-Type': 'application/json'})
        try:
            response = opener.open(req, timeout=60)
        except urllib.error.HTTPError as error:
            raise RuntimeError(error.read().decode()) from error
        with response:
            assert response.status == 200
            value = response.read()
            return json.loads(value) if 'application/json' in response.headers.get('Content-Type', '') else value
    assert request('/health/live')['live']
    assert request('/health/ready')['data']['ready']
    if phase == 'ready':
        return
    assert b'<html' in request('/').lower()
    session = request('/api/session')['data']
    assert session['is_installation_owner'] and session['operational_timezone'] == 'UTC'
    # The built-in extension folders with dashboard files, which their cards in Settings use. A start loads them all, also
    # those that nothing selects, and they stay dormant until they are set up.
    assert (sorted(item['id'] for item in request('/api/root/extensions')['data']['extensions'])
            == ['fastmail', 'google', 'slack', 'whatsapp'])
    def command_line(process):
        try:
            return process.read_bytes()
        except OSError:
            return b''
    assert not [p for p in Path('/proc').glob('[0-9]*/cmdline') if b'whatsapp-personal' in command_line(p)]
    state = root.parent / 'acceptance-state.json'
    db = root / 'instance/operations/.runtime/operations.sqlite3'
    marker = root / 'instance/operations/acceptance.txt'
    if phase == 'write':
        result = request('/api/root/operations/tasks_create', {'scope': 'global',
            'title': 'Synthetic native package acceptance', 'idempotency_key': 'native-acceptance-task-1'})
        assert result['status'] == 'ok', result
        with sqlite3.connect(db) as connection:
            task_id = connection.execute('SELECT id FROM tasks WHERE title=?',
                ('Synthetic native package acceptance',)).fetchone()[0]
            tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            telegram = connection.execute("SELECT id FROM extensiontables WHERE id='telegram'").fetchall()
        # Telegram is a built-in extension folder now: a start makes its nine tables and records them, selected by nobody.
        assert {name for name in tables if name.startswith('telegram_')} == {
            'telegram_state', 'telegram_updates', 'telegram_messages', 'telegram_outbox', 'telegram_events',
            'telegram_signoff_posts', 'telegram_owner_inputs', 'telegram_cleanup_jobs', 'telegram_file_payloads'}, sorted(tables)
        assert telegram == [('telegram',)], telegram
        marker.write_text('Synthetic acceptance record: preserve across restart and update.\n')
        state.write_text(json.dumps({'task_id': task_id, 'database_inode': db.stat().st_ino,
            'marker_sha256': hashlib.sha256(marker.read_bytes()).hexdigest(), 'owner': session['principal_id']}))
    else:
        saved = json.loads(state.read_text())
        assert session['principal_id'] == saved['owner']
        result = request('/api/root/operations/tasks_get', {'scope': 'global', 'task_id': saved['task_id']})
        assert result['status'] == 'ok', result
        assert db.stat().st_ino == saved['database_inode']
        assert hashlib.sha256(marker.read_bytes()).hexdigest() == saved['marker_sha256']
    print(json.dumps({'phase': phase, 'dashboard': 'ok', 'readiness': 'ok', 'owner': 'ok', 'record': 'ok'}))


def whatsapp(root):
    """The built-in extension folder carries its helper, which runs here; nothing selects the extension and no account is used."""
    import selectors
    factories = [item['factory'] for item in json.loads((root / 'instance/config/extensions.json').read_text())['extensions']]
    assert 'qorqut_whatsapp.extension:create' not in factories, factories
    helper = root / 'runtime/src/qorqut-code/extensions/whatsapp/code/qorqut_whatsapp/bin/whatsapp-personal'
    assert helper.is_file() and os.access(helper, os.X_OK), helper
    assert not list((root / 'runtime/venv/lib/python3.12/site-packages').glob('qorqut_whatsapp*')), 'a WhatsApp wheel is installed'
    packets = [{'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': {'protocolVersion': '2025-03-26', 'capabilities': {},
                'clientInfo': {'name': 'synthetic-native-acceptance', 'version': '1'}}},
               {'jsonrpc': '2.0', 'method': 'notifications/initialized'}, {'jsonrpc': '2.0', 'id': 2, 'method': 'tools/list'}]
    process = subprocess.Popen([helper, 'mcp', '--socket', root / 'instance/operations/.runtime/absent-synthetic-whatsapp.sock'],
                               stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        with selectors.DefaultSelector() as ready:
            ready.register(process.stdout, selectors.EVENT_READ)
            process.stdin.write(json.dumps(packets[0]) + '\n'); process.stdin.flush()
            assert ready.select(15), 'Helper initialize timed out'
            assert json.loads(process.stdout.readline())['id'] == 1
            process.stdin.write(''.join(json.dumps(item) + '\n' for item in packets[1:])); process.stdin.flush()
            assert ready.select(15), 'Helper tools listing timed out'
            listed = json.loads(process.stdout.readline())['result']['tools']
    finally:
        process.stdin.close()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill(); process.wait()
        process.stdout.close(); process.stderr.close()
    assert 'whatsapp_read' in {tool['name'] for tool in listed}, listed


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--archive', type=Path)
    parser.add_argument('--output', type=Path)
    parser.add_argument('--previous-archive', type=Path,
                        help='an earlier release built with data carry; adds the carry cases (needs a different version)')
    parser.add_argument('--inside', choices=('ready', 'tools', 'write', 'restart', 'update', 'repeat-update', 'carry-check'))
    args = parser.parse_args()
    if args.inside:
        inside(args.inside)
        return
    if not args.archive or not args.output:
        parser.error('--archive and --output are required')
    archive, output = args.archive.resolve(), args.output.resolve()
    previous = args.previous_archive.resolve() if args.previous_archive else None
    if previous is not None and not previous.is_file():
        parser.error('--previous-archive is not a file: ' + str(previous))
    output.mkdir(parents=True, exist_ok=False)
    installation = output / 'install'
    installation.mkdir()
    carry_installation = output / 'install-carry' if previous is not None else None
    if carry_installation is not None:
        carry_installation.mkdir()
    name = 'qorqbot-acceptance-' + uuid.uuid4().hex[:12]
    result = {'format': 1, 'archive_sha256': hashlib.file_digest(archive.open('rb'), 'sha256').hexdigest(),
              'image': IMAGE, 'network': 'none', 'uid': os.getuid(), 'checks': [], 'passed': False}
    application = None
    application_root = INSTALL
    def command(argv, label, *, expected=0, timeout=600):
        with (output / (label + '.log')).open('ab') as log:
            completed = subprocess.run(list(map(str, argv)), stdout=log, stderr=subprocess.STDOUT, timeout=timeout)
        if completed.returncode != expected:
            raise RuntimeError(f'{label} returned {completed.returncode}; inspect its log')
        result['checks'].append(label)
        return completed
    def where(root):
        # The inside phases read their installation folder from QORQBOT_CHECK_ROOT; the first folder is their default.
        return ['-w', root, *(['-e', 'QORQBOT_CHECK_ROOT=' + root] if root != INSTALL else [])]
    def execute(argv, label, *, root=INSTALL, **kwargs):
        return command(['docker', 'exec', *where(root), name, *argv], label, **kwargs)
    python = ['/usr/bin/python3.12', '-I', '-B', '/check.py', '--inside']
    def start(label, root=INSTALL):
        nonlocal application, application_root
        application_root = root
        with (output / (label + '-app.log')).open('ab') as log:
            application = subprocess.Popen(['docker', 'exec', *where(root), name, './qorqbot'], stdout=log, stderr=subprocess.STDOUT)
        with (output / (label + '-ready.log')).open('ab') as log:
            deadline = time.monotonic() + 120
            while time.monotonic() < deadline:
                if application.poll() is not None:
                    raise RuntimeError('Application exited: ' + label)
                probe = subprocess.run(['docker', 'exec', name, *python, 'ready'], stdout=log, stderr=subprocess.STDOUT, timeout=15)
                if probe.returncode == 0:
                    return
                time.sleep(1)
        raise RuntimeError('Application readiness timed out: ' + label)
    def stop(label, root=INSTALL):
        nonlocal application
        execute(['./qorqbot', 'stop'], label, root=root)
        if application.wait(timeout=60) != 0:
            raise RuntimeError('Application did not shut down cleanly: ' + label)
        application = None
    def carry_cases():
        """Update from the previous release to this one with data of its own, and the ways that update can stop."""
        old, new = carry_pair(previous, archive)
        result['carry_cases'] = {'previous_archive_sha256': hashlib.file_digest(previous.open('rb'), 'sha256').hexdigest(),
                                 'previous_version': old, 'candidate_version': new, 'passed': False}
        sha, folder = result['archive_sha256'], carry_installation / 'qorqbot'
        def install_previous(prefix):
            command(['docker', 'exec', name, 'tar', '-xzf', '/previous.tar.gz', '-C', '/install-carry'], prefix + '-extract')
            if not (folder / 'runtime/update_carry.py').is_file():
                raise RuntimeError(PREDATES_CARRY)
            execute(['./qorqbot', 'verify'], prefix + '-verify', root=CARRY)
            execute(['./qorqbot', 'setup'], prefix + '-setup', root=CARRY)
            if installed_version(folder) != old:
                raise RuntimeError(f'The previous archive installed version {installed_version(folder)}, not {old}')
        def run_previous(prefix):
            start(prefix + '-start', CARRY)
            execute(python + ['write'], prefix + '-write', root=CARRY)
            stop(prefix + '-stop', CARRY)
        first = len(result['checks'])
        install_previous('carry-install-previous')
        record_case(result, output, 'carry-install-previous', first, previous_version=old)
        first = len(result['checks'])
        run_previous('carry-previous-records')
        record_case(result, output, 'carry-previous-records', first)
        first = len(result['checks'])
        execute(['./qorqbot', 'update', '/download.tar.gz', '--sha256', sha], 'carry-update-install', root=CARRY)
        if installed_version(folder) != new:
            raise RuntimeError(f'After the update the installation runs {installed_version(folder)}, not {new}')
        start('carry-update-start', CARRY)
        execute(python + ['update'], 'carry-update-records', root=CARRY)
        execute(['./qorqbot', 'verify'], 'carry-update-verify', root=CARRY)
        stop('carry-update-stop', CARRY)
        journal = json.loads((folder / '.run/update.json').read_text())
        shutil.copyfile(folder / '.run/update.json', output / 'carry-update-journal.json')
        record_case(result, output, 'carry-update', first, from_version=old, to_version=new,
                    journal_phase=journal.get('phase'), data_carried='carry' in journal)
        keep_inner_logs(carry_installation, output, 'carry-update-')
        def interrupted(case, after_data):
            """A fresh installation of the previous release, updated again but killed during the carry: at once when the
            journal says carrying (before the carry changed saved data), or once the saved data differs from the backup."""
            first = len(result['checks'])
            clear_folder(carry_installation)
            install_previous(case + '-install')
            run_previous(case + '-records')
            with (output / (case + '-update.log')).open('ab') as log:
                updater = subprocess.Popen(['docker', 'exec', *where(CARRY), name, './qorqbot', 'update', '/download.tar.gz',
                                            '--sha256', sha], stdout=log, stderr=subprocess.STDOUT)
            phases = wait_until_carrying(folder, updater)
            seconds = wait_until_data_changes(folder, updater)[1] if after_data else None
            # The updater is the one process whose command line runs this installation's runtime/update.py (./qorqbot
            # replaces itself with it); its own helper, which the updater started to carry the data, is a different command.
            found = subprocess.run(['docker', 'exec', name, 'pgrep', '-f', '--', CARRY + '/runtime/update[.]py'],
                                   capture_output=True, text=True, timeout=30).stdout.split()
            if len(found) != 1:
                raise RuntimeError(f'Expected one updater process to stop, found {found}')
            command(['docker', 'exec', name, 'kill', '-KILL', found[0]], case + '-kill')
            code = updater.wait(timeout=60)
            if code == 0:
                raise RuntimeError('The updater finished normally instead of being stopped')
            after_kill = journal_phase(folder)
            if after_kill != 'carrying':
                raise RuntimeError(f'The update did not stay interrupted: its journal phase after the kill is {after_kill!r}')
            shutil.copyfile(folder / '.run/update.json', output / (case + '-journal.json'))
            for log_name in ('carry-plan.log', 'carry-apply.log'):
                if (folder / '.update-staging' / log_name).is_file():
                    shutil.copyfile(folder / '.update-staging' / log_name, output / (case + '-' + log_name))
            execute(python + ['carry-check'], case + '-idle', root=CARRY)
            left_by_kill = changed_since_backup(folder, folder / '.update-staging/carry-backup')
            if after_data and not left_by_kill:
                raise RuntimeError('The killed carry left no saved path different from its backup record')
            execute(['./qorqbot', 'start'], case + '-start-refused', root=CARRY, expected=1, timeout=120)
            if '--recover' not in (output / (case + '-start-refused.log')).read_text():
                raise RuntimeError('The refused start does not name ./qorqbot update --recover; inspect its log')
            execute(['./qorqbot', 'update', '--recover'], case + '-recover', root=CARRY)
            if installed_version(folder) != old:
                raise RuntimeError(f'After recovery the installation runs {installed_version(folder)}, not {old}')
            # The update's record of its backup is kept with the other retained update files.
            kept = sorted(folder.glob('.updates/*/update-staging/carry-backup'))
            left_after_recover = changed_since_backup(folder, kept[0]) if len(kept) == 1 else 'backup record not found'
            if after_data and left_after_recover != []:
                raise RuntimeError(f'After recovery these saved paths still differ from the backup record: {left_after_recover}')
            start(case + '-restart', CARRY)
            execute(python + ['restart'], case + '-restart-records', root=CARRY)
            stop(case + '-restart-stop', CARRY)
            record_case(result, output, case, first, journal_phases_seen=phases, updater_exit_code=code,
                        journal_phase_after_kill=after_kill, recovered_version=old,
                        seconds_from_carrying_to_first_change=seconds,
                        saved_paths_changed_by_the_killed_carry=left_by_kill[:50],
                        saved_paths_different_from_backup_after_recover=left_after_recover)
            keep_inner_logs(carry_installation, output, case + '-')
        interrupted('carry-interrupted-before-data', False)
        interrupted('carry-interrupted-after-data', True)
        # The same folder again (the previous release, recovered): a wrong checksum changes nothing.
        first = len(result['checks'])
        execute(['./qorqbot', 'update', '/download.tar.gz', '--sha256', '0' * 64], 'carry-refused-checksum-update', root=CARRY, expected=1)
        execute(['./qorqbot', 'verify'], 'carry-refused-checksum-verify', root=CARRY)
        if installed_version(folder) != old:
            raise RuntimeError(f'After the refused update the installation runs {installed_version(folder)}, not {old}')
        record_case(result, output, 'carry-refused-checksum', first, installed_version=old)
        keep_inner_logs(carry_installation, output, 'carry-refused-checksum-')
        result['carry_cases']['passed'] = True
    try:
        command(['docker', 'build', '-f', Path(__file__).with_name('check-native.Dockerfile'),
                 '-t', IMAGE, Path(__file__).parent], 'prerequisite-image')
        result['image_id'] = subprocess.check_output(['docker', 'image', 'inspect', IMAGE, '--format', '{{.Id}}'], text=True).strip()
        command(['docker', 'run', '-d', '--name', name, '--network', 'none', '--user', f'{os.getuid()}:{os.getgid()}',
            '-e', 'QORQUT_TIMEZONE=UTC',
            '--mount', f'type=bind,src={archive},dst=/download.tar.gz,readonly',
            '--mount', f'type=bind,src={installation},dst=/install',
            '--mount', f'type=bind,src={Path(__file__).resolve()},dst=/check.py,readonly',
            *([] if previous is None else ['--mount', f'type=bind,src={previous},dst=/previous.tar.gz,readonly',
                                           '--mount', f'type=bind,src={carry_installation},dst=/install-carry']),
            IMAGE, '/bin/sleep', 'infinity'], 'container')
        # Docker can add mount-point stubs to the container layer itself. The
        # application must introduce no changes beyond this initial layer.
        command(['docker', 'diff', name], 'container-baseline')
        command(['docker', 'exec', name, 'tar', '-xzf', '/download.tar.gz', '-C', '/install'], 'extract')
        execute(['./qorqbot', 'verify'], 'verify')
        execute(['./qorqbot', 'setup'], 'offline-setup')
        execute(python + ['tools'], 'system-tools-and-missing-dependency')
        execute(['./qorqbot', 'status'], 'stopped-status', expected=1)
        start('first-start')
        execute(python + ['write'], 'write')
        execute(['./qorqbot', 'update', '/download.tar.gz', '--sha256', result['archive_sha256']], 'running-update-refused', expected=1)
        stop('first-stop')
        if list((installation / 'qorqbot/runtime/src').rglob('__pycache__')):
            raise RuntimeError('Application startup wrote bytecode into its verified source snapshot')
        start('restart')
        execute(python + ['restart'], 'restart')
        stop('restart-stop')
        execute(['./qorqbot', 'update', '/download.tar.gz', '--sha256', '0' * 64], 'bad-checksum-refused', expected=1)
        for phase in ('update', 'repeat-update'):
            execute(['./qorqbot', 'update', '/download.tar.gz', '--sha256', result['archive_sha256']], phase + '-install')
            start(phase)
            execute(python + [phase], phase + '-records')
            stop(phase + '-stop')
        command(['docker', 'diff', name], 'container-writes')
        if (sorted((output / 'container-writes.log').read_text().splitlines()) !=
                sorted((output / 'container-baseline.log').read_text().splitlines())):
            raise RuntimeError('Unexpected writes outside the mounted installation; inspect container-writes.log')
        if {path.name for path in installation.iterdir()} != {'qorqbot', 'acceptance-state.json'}:
            raise RuntimeError('Unexpected writes beside the installation folder')
        if previous is None:
            result['carry_cases'] = 'not run (no previous archive)'
        else:
            carry_cases()
        result['passed'] = True
    finally:
        keep_inner_logs(installation, output)
        if carry_installation is not None and not result['passed']:
            keep_inner_logs(carry_installation, output, 'carry-failed-')
        if application is not None:
            subprocess.run(['docker', 'exec', *where(application_root), name, './qorqbot', 'stop'], capture_output=True, timeout=60)
        subprocess.run(['docker', 'rm', '-f', name], capture_output=True, timeout=60)
        (output / 'RESULT.json').write_text(json.dumps(result, indent=2) + '\n')
    print(json.dumps({'passed': result['passed'], 'checks': len(result['checks']), 'report': str(output / 'RESULT.json')}))


if __name__ == '__main__':
    main()
