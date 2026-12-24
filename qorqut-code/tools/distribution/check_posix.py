#!/usr/bin/env python3
"""Check an exact native archive on macOS or Linux with synthetic local records.

Runs on the target OS. It never installs OS tools, connects accounts or changes
an existing installation. Use a new short --output path, e.g. /tmp/qb-mac-check.

With --previous-archive (an earlier release built with data carry) it ends with the carry cases of check_native.py in a
second installation folder: update from that release to --archive with its records, an update killed twice during the
carry (before it has changed saved data, and after) and then recovered, and a refused checksum.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import platform
import shutil
import socket
import subprocess
import sys
import tarfile
import time


def owned_processes_report(root, output, label):
    """Diagnostic only: record the processes the launcher counts as this installation's. Never raises, never changes a result."""
    lines = ['label: ' + label, 'root: ' + str(root), 'time: ' + time.strftime('%Y-%m-%dT%H:%M:%S%z')]
    try:
        keep = sys.dont_write_bytecode
        sys.dont_write_bytecode = True
        try:
            import importlib.util
            spec = importlib.util.spec_from_file_location('qorqbot_launcher_diagnostic', root / 'runtime/launch.py')
            launcher = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(launcher)
            owned = sorted(int(pid) for pid in launcher.installation_processes(root))
            lines.append('launcher-owned pids: ' + (' '.join(map(str, owned)) or 'none'))
        finally:
            sys.dont_write_bytecode = keep
    except BaseException as error:
        owned = None
        lines.append('launcher detection failed: ' + type(error).__name__ + ': ' + str(error)[:500])
    try:
        table = subprocess.run(['ps', '-axo', 'pid=,ppid=,etime=,command='], capture_output=True, text=True, timeout=20).stdout.splitlines()
        lines.append('pid ppid elapsed command')
        for row in table:
            fields = row.split(None, 3)
            if len(fields) < 4 or not fields[0].isdigit():
                continue
            if owned is not None and int(fields[0]) in owned:
                lines.append(row.strip())
            elif str(root) in fields[3]:
                lines.append('(command mentions root, not launcher-owned) ' + row.strip())
    except BaseException as error:
        lines.append('ps failed: ' + type(error).__name__ + ': ' + str(error)[:500])
    try:
        (output / ('owned-processes-' + label + '.log')).write_text('\n'.join(lines) + '\n')
    except BaseException:
        pass


def load_check_native():
    """check_native.py beside this file: the inside phases and the carry cases' shared helpers."""
    import importlib.util
    keep = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        spec = importlib.util.spec_from_file_location('check_native', Path(__file__).with_name('check_native.py'))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    finally:
        sys.dont_write_bytecode = keep


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--archive', type=Path, required=True)
    p.add_argument('--previous-archive', type=Path,
                   help='an earlier release built with data carry; adds the carry cases (needs a different version)')
    p.add_argument('--output', type=Path, required=True)
    p.add_argument('--port', type=int, default=18449)
    a = p.parse_args()
    archive, output = a.archive.resolve(), a.output.resolve()
    previous = a.previous_archive.resolve() if a.previous_archive else None
    if previous is not None and not previous.is_file():
        p.error('--previous-archive is not a file: ' + str(previous))
    if output.exists():
        raise ValueError('Output must be a new short path')
    with socket.socket() as probe:
        probe.bind(('127.0.0.1', a.port))
    output.mkdir(parents=True, mode=0o700)
    installation = output / 'i'
    installation.mkdir()
    root = installation / 'qorqbot'
    carry_installation = output / 'i-carry' if previous is not None else None
    if carry_installation is not None:
        carry_installation.mkdir()
    carry_root = carry_installation / 'qorqbot' if previous is not None else None
    env = {'PATH': os.environ.get('PATH', os.defpath), 'LANG': 'C.UTF-8'}
    if os.environ.get('QORQUT_PYTHON'):
        env['QORQUT_PYTHON'] = os.environ['QORQUT_PYTHON']
    caller = output / 'user'
    caller.mkdir()
    env.update(HOME=str(caller), QORQUT_TIMEZONE='UTC', QORQBOT_CHECK_ROOT=str(root),
               QORQBOT_CHECK_URL=f'http://127.0.0.1:{a.port}', PYTHONDONTWRITEBYTECODE='1',
               CODEX_HOME=str(caller / '.codex'), CLAUDE_CONFIG_DIR=str(caller / '.claude'))
    result = {'format': 1, 'archive': archive.name, 'archive_sha256': hashlib.file_digest(archive.open('rb'), 'sha256').hexdigest(),
              'system': platform.system(), 'machine': platform.machine(), 'os_version': platform.platform(),
              'real_accounts_used': False, 'checks': [], 'passed': False}
    app = None
    app_root = root
    def environment(at):
        # The inside phases read their installation folder from QORQBOT_CHECK_ROOT; the first folder is the default here.
        return env if at == root else dict(env, QORQBOT_CHECK_ROOT=str(at))
    def command(argv, label, expected=0, timeout=300, at=root):
        with (output / (label + '.log')).open('ab') as log:
            done = subprocess.run(list(map(str, argv)), env=environment(at), cwd=at, stdout=log, stderr=subprocess.STDOUT, timeout=timeout)
        if done.returncode != expected:
            owned_processes_report(at, output, label + '-failed')
            raise RuntimeError(f'{label} returned {done.returncode}; inspect its log')
        result['checks'].append(label)
    def records(phase, at=root, label=None):
        command([sys.executable, '-I', '-B', Path(__file__).with_name('check_native.py'), '--inside', phase], label or phase + '-records', at=at)
    def start(label, at=root):
        nonlocal app, app_root
        app_root = at
        with (output / (label + '-app.log')).open('ab') as log:
            app = subprocess.Popen(['./qorqbot', '--port', str(a.port)], cwd=at, env=environment(at), stdout=log, stderr=subprocess.STDOUT)
        with (output / (label + '-ready.log')).open('ab') as log:
            deadline = time.monotonic() + 120
            while time.monotonic() < deadline:
                if app.poll() is not None:
                    raise RuntimeError('Application exited: ' + label)
                ready = subprocess.run([sys.executable, '-I', '-B', str(Path(__file__).with_name('check_native.py')), '--inside', 'ready'],
                                       env=environment(at), stdout=log, stderr=subprocess.STDOUT, timeout=10)
                if ready.returncode == 0:
                    result['checks'].append(label)
                    return
                time.sleep(1)
        raise RuntimeError('Readiness timed out: ' + label)
    def stop(label, at=root):
        nonlocal app
        command(['./qorqbot', 'stop'], label, at=at)
        if app.wait(timeout=60) != 0:
            raise RuntimeError('Application did not shut down cleanly')
        app = None
    def carry_cases():
        """The carry cases of check_native.py in a second installation folder, run directly on this computer."""
        native = load_check_native()
        old, new = native.carry_pair(previous, archive)
        result['carry_cases'] = {'previous_archive_sha256': hashlib.file_digest(previous.open('rb'), 'sha256').hexdigest(),
                                 'previous_version': old, 'candidate_version': new, 'passed': False}
        sha = result['archive_sha256']
        def install_previous(prefix):
            with tarfile.open(previous) as package:
                package.extractall(carry_installation, filter='data')
            result['checks'].append(prefix + '-extract')
            if not (carry_root / 'runtime/update_carry.py').is_file():
                raise RuntimeError(native.PREDATES_CARRY)
            command(['./qorqbot', 'verify'], prefix + '-verify', at=carry_root)
            command(['./qorqbot', 'setup'], prefix + '-setup', at=carry_root)
            if native.installed_version(carry_root) != old:
                raise RuntimeError(f'The previous archive installed version {native.installed_version(carry_root)}, not {old}')
        def run_previous(prefix):
            start(prefix + '-start', carry_root)
            records('write', carry_root, prefix + '-write')
            stop(prefix + '-stop', carry_root)
        first = len(result['checks'])
        install_previous('carry-install-previous')
        native.record_case(result, output, 'carry-install-previous', first, previous_version=old)
        first = len(result['checks'])
        run_previous('carry-previous-records')
        native.record_case(result, output, 'carry-previous-records', first)
        first = len(result['checks'])
        command(['./qorqbot', 'update', archive, '--sha256', sha], 'carry-update-install', at=carry_root)
        if native.installed_version(carry_root) != new:
            raise RuntimeError(f'After the update the installation runs {native.installed_version(carry_root)}, not {new}')
        start('carry-update-start', carry_root)
        records('update', carry_root, 'carry-update-records')
        command(['./qorqbot', 'verify'], 'carry-update-verify', at=carry_root)
        stop('carry-update-stop', carry_root)
        journal = json.loads((carry_root / '.run/update.json').read_text())
        shutil.copyfile(carry_root / '.run/update.json', output / 'carry-update-journal.json')
        native.record_case(result, output, 'carry-update', first, from_version=old, to_version=new,
                           journal_phase=journal.get('phase'), data_carried='carry' in journal)
        native.keep_inner_logs(carry_installation, output, 'carry-update-')
        def interrupted(case, after_data):
            """A fresh installation of the previous release, updated again but killed during the carry: at once when the
            journal says carrying (before the carry changed saved data), or once the saved data differs from the backup."""
            first = len(result['checks'])
            native.clear_folder(carry_installation)
            install_previous(case + '-install')
            run_previous(case + '-records')
            with (output / (case + '-update.log')).open('ab') as log:
                updater = subprocess.Popen(['./qorqbot', 'update', str(archive), '--sha256', sha], cwd=carry_root,
                                           env=environment(carry_root), stdout=log, stderr=subprocess.STDOUT)
            try:
                phases = native.wait_until_carrying(carry_root, updater)
                seconds = native.wait_until_data_changes(carry_root, updater)[1] if after_data else None
            except BaseException:
                updater.kill()
                raise
            # ./qorqbot replaces itself with the updater, so the process started here is the one to stop; its command line proves it.
            running = subprocess.run(['ps', '-p', str(updater.pid), '-o', 'command='], capture_output=True, text=True, timeout=20).stdout
            if 'runtime/update.py' not in running:
                updater.kill()
                raise RuntimeError('The process started for the update is not the updater: ' + running.strip())
            updater.kill()
            code = updater.wait(timeout=60)
            if code == 0:
                raise RuntimeError('The updater finished normally instead of being stopped')
            after_kill = native.journal_phase(carry_root)
            if after_kill != 'carrying':
                raise RuntimeError(f'The update did not stay interrupted: its journal phase after the kill is {after_kill!r}')
            shutil.copyfile(carry_root / '.run/update.json', output / (case + '-journal.json'))
            for log_name in ('carry-plan.log', 'carry-apply.log'):
                if (carry_root / '.update-staging' / log_name).is_file():
                    shutil.copyfile(carry_root / '.update-staging' / log_name, output / (case + '-' + log_name))
            records('carry-check', carry_root, case + '-idle')
            left_by_kill = native.changed_since_backup(carry_root, carry_root / '.update-staging/carry-backup')
            if after_data and not left_by_kill:
                raise RuntimeError('The killed carry left no saved path different from its backup record')
            command(['./qorqbot', 'start', '--port', str(a.port)], case + '-start-refused', expected=1, timeout=120, at=carry_root)
            if '--recover' not in (output / (case + '-start-refused.log')).read_text():
                raise RuntimeError('The refused start does not name ./qorqbot update --recover; inspect its log')
            command(['./qorqbot', 'update', '--recover'], case + '-recover', at=carry_root)
            if native.installed_version(carry_root) != old:
                raise RuntimeError(f'After recovery the installation runs {native.installed_version(carry_root)}, not {old}')
            # The update's record of its backup is kept with the other retained update files.
            kept = sorted(carry_root.glob('.updates/*/update-staging/carry-backup'))
            left_after_recover = native.changed_since_backup(carry_root, kept[0]) if len(kept) == 1 else 'backup record not found'
            if after_data and left_after_recover != []:
                raise RuntimeError(f'After recovery these saved paths still differ from the backup record: {left_after_recover}')
            start(case + '-restart', carry_root)
            records('restart', carry_root, case + '-restart-records')
            stop(case + '-restart-stop', carry_root)
            native.record_case(result, output, case, first, journal_phases_seen=phases, updater_exit_code=code,
                               journal_phase_after_kill=after_kill, recovered_version=old,
                               seconds_from_carrying_to_first_change=seconds,
                               saved_paths_changed_by_the_killed_carry=left_by_kill[:50],
                               saved_paths_different_from_backup_after_recover=left_after_recover)
            native.keep_inner_logs(carry_installation, output, case + '-')
        interrupted('carry-interrupted-before-data', False)
        interrupted('carry-interrupted-after-data', True)
        # The same folder again (the previous release, recovered): a wrong checksum changes nothing.
        first = len(result['checks'])
        command(['./qorqbot', 'update', archive, '--sha256', '0' * 64], 'carry-refused-checksum-update', expected=1, at=carry_root)
        command(['./qorqbot', 'verify'], 'carry-refused-checksum-verify', at=carry_root)
        if native.installed_version(carry_root) != old:
            raise RuntimeError(f'After the refused update the installation runs {native.installed_version(carry_root)}, not {old}')
        native.record_case(result, output, 'carry-refused-checksum', first, installed_version=old)
        native.keep_inner_logs(carry_installation, output, 'carry-refused-checksum-')
        result['carry_cases']['passed'] = True
    try:
        with tarfile.open(archive) as package:
            package.extractall(installation, filter='data')
        command(['./qorqbot', 'verify'], 'verify')
        command(['./qorqbot', 'setup'], 'offline-setup')
        command(['./qorqbot', 'status'], 'stopped-status', expected=1)
        start('first-start'); records('write')
        command(['./qorqbot', 'update', archive, '--sha256', result['archive_sha256']], 'running-update-refused', expected=1)
        stop('first-stop')
        start('restart'); records('restart'); stop('restart-stop')
        command(['./qorqbot', 'update', archive, '--sha256', '0' * 64], 'bad-checksum-refused', expected=1)
        for phase in ('update', 'repeat-update'):
            if phase == 'update':
                owned_processes_report(root, output, 'before-update-install')
            command(['./qorqbot', 'update', archive, '--sha256', result['archive_sha256']], phase + '-install')
            start(phase); records(phase); stop(phase + '-stop')
        command(['./qorqbot', 'verify'], 'verify-after')
        if any((root / 'runtime/src').rglob('__pycache__')):
            raise RuntimeError('Bytecode written into verified source snapshot')
        if previous is None:
            result['carry_cases'] = 'not run (no previous archive)'
        else:
            carry_cases()
        result['passed'] = True
    except BaseException as error:
        result['error'] = str(error)
        raise
    finally:
        if carry_installation is not None and not result['passed']:
            load_check_native().keep_inner_logs(carry_installation, output, 'carry-failed-')
        if app is not None:
            subprocess.run(['./qorqbot', 'stop'], cwd=app_root, env=environment(app_root), capture_output=True, timeout=60)
            app.wait(timeout=60)
        (output / 'RESULT.json').write_text(json.dumps(result, indent=2) + '\n')
    print(json.dumps({'passed': result['passed'], 'checks': len(result['checks']), 'report': str(output / 'RESULT.json')}))


if __name__ == '__main__':
    main()
