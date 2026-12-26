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
import socket
import subprocess
import sys
import tarfile
import time


def _load(name, path):
    """Import a file by path without writing bytecode beside it (it may lie in a verified source snapshot)."""
    import importlib.util
    keep = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        spec = importlib.util.spec_from_file_location(name, path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    finally:
        sys.dont_write_bytecode = keep


def load_check_native():
    return _load('check_native', Path(__file__).with_name('check_native.py'))


def _report_processes(root, output, label):
    """Diagnostic only: never raises and never changes a result."""
    lines = ['label: ' + label, 'root: ' + str(root), 'time: ' + time.strftime('%Y-%m-%dT%H:%M:%S%z')]
    try:
        keep = sys.dont_write_bytecode
        sys.dont_write_bytecode = True  # also for what installation_processes imports
        try:
            launcher = _load('qorqbot_launcher_diagnostic', root / 'runtime/launch.py')
            owned = sorted(int(pid) for pid in launcher.installation_processes(root))
            lines.append('launcher-owned pids: ' + (' '.join(map(str, owned)) or 'none'))
        finally:
            sys.dont_write_bytecode = keep
    except BaseException as error:
        owned = None
        lines.append('launcher detection failed: ' + type(error).__name__ + ': ' + str(error)[:500])
    try:
        table = subprocess.run(['ps', '-axo', 'pid=,ppid=,etime=,command='], capture_output=True, text=True,
                               timeout=20).stdout.splitlines()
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
    carry_root = None
    if carry_installation is not None:
        carry_installation.mkdir()
        carry_root = carry_installation / 'qorqbot'
    env = {'PATH': os.environ.get('PATH', os.defpath), 'LANG': 'C.UTF-8'}
    if os.environ.get('QORQUT_PYTHON'):
        env['QORQUT_PYTHON'] = os.environ['QORQUT_PYTHON']
    caller = output / 'user'
    caller.mkdir()
    env.update(HOME=str(caller), QORQUT_TIMEZONE='UTC', QORQBOT_CHECK_ROOT=str(root),
               QORQBOT_CHECK_URL=f'http://127.0.0.1:{a.port}', PYTHONDONTWRITEBYTECODE='1',
               CODEX_HOME=str(caller / '.codex'), CLAUDE_CONFIG_DIR=str(caller / '.claude'))
    with archive.open('rb') as stream:
        digest = hashlib.file_digest(stream, 'sha256').hexdigest()
    result = {'format': 1, 'archive': archive.name, 'archive_sha256': digest,
              'system': platform.system(), 'machine': platform.machine(), 'os_version': platform.platform(),
              'real_accounts_used': False, 'checks': [], 'passed': False}
    env['QORQBOT_CHECK_SYSTEM'] = result['system']
    app = None
    app_root = root
    inside = [sys.executable, '-I', '-B', Path(__file__).with_name('check_native.py'), '--inside']

    def environment(at):
        return env if at == root else dict(env, QORQBOT_CHECK_ROOT=str(at))

    def command(argv, label, expected=0, timeout=300, at=root):
        with (output / (label + '.log')).open('ab') as log:
            done = subprocess.run(list(map(str, argv)), env=environment(at), cwd=at, stdout=log,
                                  stderr=subprocess.STDOUT, timeout=timeout)
        if done.returncode != expected:
            _report_processes(at, output, label + '-failed')
            raise RuntimeError(f'{label} returned {done.returncode}; inspect its log')
        result['checks'].append(label)

    def records(phase, at=root, label=None):
        command([*inside, phase], label or phase + '-records', at=at)

    def update(checksum, label, **options):
        command(['./qorqbot', 'update', archive, '--sha256', checksum], label, **options)

    def start(label, at=root):
        nonlocal app, app_root
        app_root = at
        with (output / (label + '-app.log')).open('ab') as log:
            app = subprocess.Popen(['./qorqbot', '--port', str(a.port)], cwd=at, env=environment(at), stdout=log,
                                   stderr=subprocess.STDOUT)
        with (output / (label + '-ready.log')).open('ab') as log:
            deadline = time.monotonic() + 120
            while time.monotonic() < deadline:
                if app.poll() is not None:
                    raise RuntimeError('Application exited: ' + label)
                ready = subprocess.run(list(map(str, [*inside, 'ready'])), env=environment(at), stdout=log,
                                       stderr=subprocess.STDOUT, timeout=10)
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

    def unpack_previous(label):
        with tarfile.open(previous) as package:
            package.extractall(carry_installation, filter='data')
        result['checks'].append(label)

    def kill_updater(updater, case):
        # ./qorqbot execs the updater, so this process is the updater; its command line proves it.
        running = subprocess.run(['ps', '-p', str(updater.pid), '-o', 'command='], capture_output=True, text=True,
                                 timeout=20).stdout
        if 'runtime/update.py' not in running:
            updater.kill()
            raise RuntimeError('The process started for the update is not the updater: ' + running.strip())
        updater.kill()

    try:
        with tarfile.open(archive) as package:
            package.extractall(installation, filter='data')
        command(['./qorqbot', 'verify'], 'verify')
        command(['./qorqbot', 'setup'], 'offline-setup')
        command(['./qorqbot', 'status'], 'stopped-status', expected=1)
        start('first-start')
        records('write')
        update(digest, 'running-update-refused', expected=1)
        stop('first-stop')
        start('restart')
        records('restart')
        stop('restart-stop')
        update('0' * 64, 'bad-checksum-refused', expected=1)
        for phase in ('update', 'repeat-update'):
            if phase == 'update':
                _report_processes(root, output, 'before-update-install')
            update(digest, phase + '-install')
            start(phase)
            records(phase)
            stop(phase + '-stop')
        command(['./qorqbot', 'verify'], 'verify-after')
        if any((root / 'runtime/src').rglob('__pycache__')):
            raise RuntimeError('Bytecode written into verified source snapshot')
        if previous is None:
            result['carry_cases'] = 'not run (no previous archive)'
        else:
            load_check_native().carry_cases(
                result, output, carry_installation, previous, archive,
                unpack=unpack_previous,
                qorqbot=lambda arguments, label, **options: command(
                    ['./qorqbot', *arguments], label, at=carry_root, **options),
                records=lambda phase, label: records(phase, carry_root, label),
                start=lambda label: start(label, carry_root),
                stop=lambda label: stop(label, carry_root),
                begin_update=lambda arguments, log: subprocess.Popen(
                    ['./qorqbot', *map(str, arguments)], cwd=carry_root, env=environment(carry_root), stdout=log,
                    stderr=subprocess.STDOUT),
                kill=kill_updater, abandon=lambda updater: updater.kill(),
                archive_argument=archive, start_arguments=['--port', str(a.port)])
        result['passed'] = True
    except BaseException as error:
        result['error'] = str(error)
        raise
    finally:
        if carry_installation is not None and not result['passed']:
            load_check_native().keep_inner_logs(carry_installation, output, 'carry-failed-')
        if app is not None:
            subprocess.run(['./qorqbot', 'stop'], cwd=app_root, env=environment(app_root), capture_output=True,
                           timeout=60)
            app.wait(timeout=60)
        (output / 'RESULT.json').write_text(json.dumps(result, indent=2) + '\n')
    print(json.dumps({'passed': result['passed'], 'checks': len(result['checks']),
                      'report': str(output / 'RESULT.json')}))


if __name__ == '__main__':
    main()
