"""The launcher, local update request, and temporary status server."""
import contextlib
import hashlib
import http.client
import io
import json
import os
from pathlib import Path
import shutil
import signal
import socket
import sqlite3
import sys
import tarfile
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import native_launch
import native_update


# The launcher's own identity is a stand-in: on macOS it is read with an installation's completed Python environment,
# which the source tree does not have.
IDENTITY = {'boot': 'boot-1', 'start': '1'}


class Handover(Exception):
    pass


def free_port():
    with socket.socket() as probe:
        probe.bind(('127.0.0.1', 0))
        return probe.getsockname()[1]


def get(port, path, method='GET', host=None):
    conn = http.client.HTTPConnection('127.0.0.1', port, timeout=2)
    try:
        headers = {'Host': host} if host is not None else {}
        conn.request(method, path, headers=headers)
        response = conn.getresponse()
        return response.status, dict(response.getheaders()), response.read()
    finally:
        conn.close()


class RootCase(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(prefix='qbf-')
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.run = self.root / '.run'
        self.run.mkdir(mode=0o700)
        self.downloads = self.root / '.updates/downloads'
        self.downloads.mkdir(parents=True)
        self.archive = self.downloads / 'qorqbot-1.8.0-ubuntu24-x86_64.tar.gz'
        self.archive.write_bytes(b'package')
        self.port = free_port()
        self.request = {'format': 1, 'version': '1.8.0', 'archive': str(self.archive),
                        'sha256': hashlib.sha256(b'package').hexdigest(), 'port': self.port}

    def write_request(self, request=None):
        (self.run / 'update-request.json').write_text(json.dumps(self.request if request is None else request))


class DescriptionTests(unittest.TestCase):
    def test_maintainer_description_and_plain_command_help(self):
        description = ' '.join(native_update.__doc__.split())
        for phrase in ('installed runtime', 'archive and its SHA-256', 'launcher passes a request',
                       'update_carry.py', 'new runtime', 'final admission check', 'prepared', 'switched',
                       'carrying', 'complete', 'restoring', 'restored-before-start',
                       'never downloads', 'manual mode', 'after the new version has started'):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, description)
        output = io.StringIO()
        with contextlib.redirect_stdout(output), self.assertRaises(SystemExit) as exit_code:
            native_update.main(['--help'])
        self.assertEqual(exit_code.exception.code, 0)
        self.assertIn('--sha256', output.getvalue())
        self.assertIn('--apply-request', output.getvalue())
        self.assertNotIn('journal', output.getvalue())


class RequestValidationTests(RootCase):
    def test_valid_requests_accept_boundaries_and_prerelease(self):
        for changes in ({}, {'port': 1024}, {'port': 65535}, {'version': '1.8.0-rc.1'}):
            with self.subTest(changes=changes):
                request = {**self.request, **changes}
                self.write_request(request)
                self.assertEqual(native_launch.read_update_request(self.root), request)
                (self.run / 'update-request.json').unlink()
        self.assertIsNone(native_launch.read_update_request(self.root))

    def test_every_invalid_rule_moves_request_aside(self):
        nested = self.downloads / 'nested'
        nested.mkdir()
        (nested / 'package').write_bytes(b'x')
        outside = self.root / 'outside'
        outside.write_bytes(b'x')
        link = self.downloads / 'link'
        link.symlink_to(self.archive)
        cases = [
            {}, {**self.request, 'extra': True}, {key: value for key, value in self.request.items() if key != 'sha256'},
            {**self.request, 'format': 2}, {**self.request, 'format': True},
            {**self.request, 'version': '1.8'}, {**self.request, 'version': '1.8.0+build'},
            {**self.request, 'version': 1}, {**self.request, 'archive': str(link)},
            {**self.request, 'archive': str(nested / 'package')}, {**self.request, 'archive': str(outside)},
            {**self.request, 'archive': str(self.downloads / 'missing')}, {**self.request, 'archive': str(self.downloads)},
            {**self.request, 'archive': 'relative.tar.gz'}, {**self.request, 'archive': None},
            {**self.request, 'sha256': 'A' * 64}, {**self.request, 'sha256': 'a' * 63},
            {**self.request, 'sha256': 'g' * 64}, {**self.request, 'sha256': None},
            {**self.request, 'port': 1023}, {**self.request, 'port': 65536},
            {**self.request, 'port': True}, {**self.request, 'port': '1234'},
        ]
        for index, request in enumerate(cases):
            with self.subTest(request=request):
                self.write_request(request)
                self.assertIsNone(native_launch.read_update_request(self.root))
                self.assertFalse((self.run / 'update-request.json').exists())
                self.assertEqual(len(list(self.run.glob('update-request.refused-*.json'))), index + 1)
        (self.run / 'update-request.json').write_text('{')
        self.assertIsNone(native_launch.read_update_request(self.root))
        self.assertEqual(len(list(self.run.glob('update-request.refused-*.json'))), len(cases) + 1)


class LauncherTests(RootCase):
    def setUp(self):
        super().setUp()
        for sig in (signal.SIGTERM, signal.SIGINT):
            self.addCleanup(signal.signal, sig, signal.getsignal(sig))

    def exercise(self, codes, *, stop=False):
        environments, handovers = [], []
        class Child:
            def __init__(self, code):
                self.code, self.ended, self.returncode = code, False, None
            def poll(self):
                return self.returncode if self.ended else None
            def wait(self, timeout=None):
                self.ended, self.returncode = True, self.code
                if stop and self.code == native_launch.RESTART:
                    signal.raise_signal(signal.SIGTERM)
                return self.code
            def send_signal(self, sig):
                pass
            def terminate(self):
                self.ended, self.returncode = True, -signal.SIGTERM
        def popen(argv, **kwargs):
            environments.append(kwargs['env'])
            return Child(codes.pop(0))
        def execv(command, argv):
            handovers.append((command, argv))
            raise Handover
        response = mock.MagicMock()
        response.__enter__.return_value.status = 200
        opener = mock.Mock()
        opener.open.return_value = response
        env = {'PATH': '/bin'}
        with mock.patch.object(native_launch.subprocess, 'Popen', side_effect=popen), \
                mock.patch.object(native_launch.urllib.request, 'build_opener', return_value=opener), \
                mock.patch.object(native_launch, 'identity', return_value=IDENTITY), \
                mock.patch.object(native_launch.os, 'execv', side_effect=execv), \
                contextlib.redirect_stdout(io.StringIO()):
            try:
                result = native_launch.run_service(['child'], env=env, cwd=self.root, log=io.BytesIO(),
                         state=self.run / 'app.json', url=f'http://127.0.0.1:{self.port}', show=False)
            except Handover:
                result = 'handover'
        self.assertNotIn('QORQBOT_IN_APP_UPDATE', env)
        self.assertTrue(all(item['QORQBOT_IN_APP_UPDATE'] == '1' for item in environments))
        return result, environments, handovers

    def test_setup_environment_does_not_inherit_the_service_capability(self):
        with mock.patch.dict(os.environ, {'QORQBOT_IN_APP_UPDATE': '1'}):
            env = native_launch.environment(self.root, self.root / 'instance/home')
        self.assertNotIn('QORQBOT_IN_APP_UPDATE', env)

    def test_valid_request_hands_over_without_starting_another_child(self):
        self.write_request()
        result, environments, calls = self.exercise([native_launch.RESTART])
        command = str(self.root / 'qorqbot')
        self.assertEqual((result, len(environments)), ('handover', 1))
        self.assertEqual(calls, [(command, [command, 'update', '--apply-request'])])
        self.assertTrue((self.run / 'update-request.json').exists())

    def test_invalid_or_missing_request_keeps_plain_restart(self):
        for invalid in (True, False):
            with self.subTest(invalid=invalid):
                if invalid:
                    self.write_request({**self.request, 'format': 2})
                result, environments, calls = self.exercise([native_launch.RESTART, 0])
                self.assertEqual((result, len(environments), calls), (0, 2, []))
        self.assertEqual(len(list(self.run.glob('update-request.refused-*.json'))), 1)

    def test_stop_on_restart_removes_the_request(self):
        self.write_request()
        result, environments, calls = self.exercise([native_launch.RESTART], stop=True)
        self.assertEqual((result, len(environments), calls), (0, 1, []))
        self.assertFalse((self.run / 'update-request.json').exists())


CARRY = '''
import os
class RestoreFailed(RuntimeError): pass
def backup(root, env, record, save, progress):
    progress('backup', 'running')
    record['phase'] = 'backed-up'
    record['carry'] = {'backup': '.update-staging/carry-backup', 'paths': []}
    save(record)
    progress('backup', 'done')
def run(root, env, record, save, progress, instance_lock):
    if os.environ.get('TEST_CARRY_INTERRUPT'):
        progress('backup', 'running')
        progress('backup', 'done')
        progress('database', 'running')
        record['phase'] = 'carrying'
        save(record)
        raise RestoreFailed('Restore failed')
    mode = os.environ.get('TEST_CARRY_REFUSE')
    if mode:
        # Like the shipped carry: a step it started is marked failed (or left running) before the refusal arrives.
        done = [(step, state) for step in ('backup', 'database', 'instructions') for state in ('running', 'done')]
        marks = {'backup': [('backup', 'running'), ('backup', 'failed')],
                 'agents': done + [('agents', 'running'), ('agents', 'failed')],
                 'running': done[:3], 'unmarked': []}
        for step, state in marks[mode]:
            progress(step, state)
        raise ValueError('The update was refused.')
    return False
def restore(root, record): pass
'''


class FakeLauncher:
    TREG_FACTORY = 'treg:create'
    OPENROUTER_FACTORY = 'openrouter:create'
    WHATSAPP_FACTORY = 'whatsapp:create'
    TELEGRAM_FACTORY = 'telegram:create'
    GOOGLE_FACTORY = 'google:create'
    SLACK_FACTORY = 'slack:create'
    FASTMAIL_FACTORY = 'fastmail:create'
    read_json = staticmethod(native_launch.read_json)
    save_json = staticmethod(native_launch.save_json)
    identity = staticmethod(lambda pid: IDENTITY)
    read_update_request = staticmethod(native_launch.read_update_request)
    installation_processes = staticmethod(lambda root: [])
    require_completed_extension_installs = staticmethod(lambda runtime: None)
    environment = staticmethod(lambda root, home: dict(os.environ))
    require_no_terminal_agents = staticmethod(lambda root, env: None)
    stop_managed_hosts = staticmethod(lambda root, env: None)
    stop_agent_browsers = staticmethod(lambda root: None)
    verify = staticmethod(lambda runtime: native_launch.read_json(runtime / 'PAYLOAD.json'))


class RequestModeTests(RootCase):
    def setUp(self):
        super().setUp()
        self.runtime = self.root / 'runtime'
        self.runtime.mkdir()
        self.target = ['core', 1, 'a' * 64]
        (self.runtime / 'PAYLOAD.json').write_text(json.dumps({'version': '1.7.0', 'schema_target': self.target}))
        (self.runtime / 'update_carry.py').write_text(CARRY)
        (self.runtime / 'update.py').write_text('')
        (self.root / 'qorqbot').write_text('old launcher')
        db_dir = self.root / 'instance/operations/.runtime'
        db_dir.mkdir(parents=True)
        with sqlite3.connect(db_dir / 'operations.sqlite3') as db:
            db.execute('CREATE TABLE target_identity (id TEXT, name TEXT, version INTEGER, digest TEXT)')
            db.execute('INSERT INTO target_identity VALUES (?, ?, ?, ?)', ('target', *self.target))
        config = self.root / 'instance/config'
        config.mkdir()
        (config / 'extensions.json').write_text('{"extensions": []}')
        (self.root / 'instance/home').mkdir()
        with tarfile.open(self.archive, 'w:gz') as tar:
            for name, value in (('runtime/PAYLOAD.json', json.dumps({'version': '1.8.0', 'schema_target': self.target})),
                                ('runtime/update_carry.py', CARRY), ('qorqbot', 'new launcher')):
                data = value.encode()
                member = tarfile.TarInfo('qorqbot/' + name)
                member.size = len(data)
                tar.addfile(member, io.BytesIO(data))
        self.request['sha256'] = hashlib.sha256(self.archive.read_bytes()).hexdigest()
        self.write_request()
        self.exec_calls = []
        self.run_calls = []

    def perform(self, *, stop=False):
        original_unpack = native_update.unpack
        def unpack(*args):
            self.assertTrue((self.run / 'app.json').is_file())
            self.assertTrue((self.run / 'update-request.taken.json').is_file())
            if stop:
                signal.raise_signal(signal.SIGTERM)
            return original_unpack(*args)
        def run(command, **kwargs):
            self.run_calls.append(command)
            status, _, body = get(self.port, '/api/root/app-update')
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body)['data']['phase'], 'installing')
            self.assertTrue((self.run / 'app.json').exists())
            return mock.Mock(returncode=0)
        with mock.patch.object(native_update, '__file__', str(self.runtime / 'update.py')), \
                mock.patch.object(native_update, 'load_launcher', return_value=FakeLauncher), \
                mock.patch.object(native_update, 'unpack', side_effect=unpack), \
                mock.patch.object(native_update.subprocess, 'run', side_effect=run), \
                mock.patch.object(native_update.os, 'execv', side_effect=lambda *args: self.exec_calls.append(args)):
            return native_update.main(['--apply-request'])

    def test_success_takes_request_serves_progress_and_starts_same_port(self):
        self.assertEqual(self.perform(), 0)
        progress = json.loads((self.run / 'update-progress.json').read_text())
        self.assertEqual((progress['state'], progress['message'], progress['from'], progress['version']),
                         ('done', None, '1.7.0', '1.8.0'))
        self.assertIsNotNone(progress['finished_at'])
        self.assertEqual([(step['id'], step['state']) for step in progress['steps']], [
            ('stop', 'done'), ('unpack', 'done'), ('check', 'done'), ('switch', 'done'), ('setup', 'done'),
            ('backup', 'done'), ('database', 'skipped'), ('instructions', 'skipped'), ('agents', 'skipped'),
            ('verify', 'done'), ('start', 'done')])
        command = str(self.root / 'qorqbot')
        self.assertEqual(self.exec_calls, [(command, [command, 'start', '--port', str(self.port), '--no-open'])])
        self.assertFalse((self.run / 'app.json').exists())
        self.assertFalse((self.run / 'update-request.json').exists())
        self.assertEqual(len(self.run_calls), 3)

    def test_refusal_reports_old_version_and_starts_it(self):
        self.request['sha256'] = '0' * 64
        self.write_request()
        self.assertEqual(self.perform(), 0)
        progress = json.loads((self.run / 'update-progress.json').read_text())
        self.assertEqual(progress['state'], 'failed')
        self.assertTrue(progress['message'].endswith('Qorqbot 1.7.0 is running unchanged.'))
        self.assertEqual(next(s['state'] for s in progress['steps'] if s['id'] == 'check'), 'failed')
        self.assertEqual(len(self.exec_calls), 1)
        self.assertFalse((self.run / 'app.json').exists())

    def test_failure_between_steps_marks_first_pending_step(self):
        with mock.patch.object(native_update.shutil, 'copy2', side_effect=OSError('Copy failed')):
            self.assertEqual(self.perform(), 0)
        progress = json.loads((self.run / 'update-progress.json').read_text())
        states = {step['id']: step['state'] for step in progress['steps']}
        self.assertEqual(progress['state'], 'failed')
        self.assertEqual([states[name] for name in ('stop', 'unpack', 'check')], ['done', 'done', 'done'])
        self.assertEqual(states['switch'], 'failed')
        self.assertEqual(states['setup'], 'pending')

    def refused(self, mode):
        with mock.patch.dict(os.environ, {'TEST_CARRY_REFUSE': mode}):
            self.assertEqual(self.perform(), 0)
        progress = json.loads((self.run / 'update-progress.json').read_text())
        self.assertEqual(progress['state'], 'failed')
        self.assertTrue(progress['message'].startswith('The update was refused.'))
        self.assertEqual(len(self.exec_calls), 1)
        return {step['id']: step['state'] for step in progress['steps']}

    def test_carry_refusal_at_a_step_it_marked_leaves_that_one_step_failed(self):
        states = self.refused('agents')
        self.assertEqual([name for name, state in states.items() if state == 'failed'], ['agents'])
        self.assertEqual([states[name] for name in ('backup', 'database', 'instructions')], ['done'] * 3)
        self.assertEqual(states['verify'], 'pending')

    def test_carry_refusal_at_the_backup_leaves_only_the_backup_failed(self):
        states = self.refused('backup')
        self.assertEqual([name for name, state in states.items() if state == 'failed'], ['backup'])
        self.assertEqual([states[name] for name in ('database', 'instructions', 'agents', 'verify')], ['pending'] * 4)

    def test_failure_with_no_step_marked_or_running_marks_the_first_pending_step(self):
        states = self.refused('unmarked')       # the backup is done before the carry starts, so the database comes next
        self.assertEqual([name for name, state in states.items() if state == 'failed'], ['database'])
        self.assertEqual(states['backup'], 'done')
        self.assertEqual([states[name] for name in ('instructions', 'agents', 'verify')], ['pending'] * 3)

    def test_failure_while_a_step_is_running_marks_that_step(self):
        states = self.refused('running')
        self.assertEqual([name for name, state in states.items() if state == 'failed'], ['database'])
        self.assertEqual(states['backup'], 'done')
        self.assertEqual([states[name] for name in ('instructions', 'agents', 'verify')], ['pending'] * 3)

    def test_stop_is_remembered_until_the_update_finishes(self):
        self.assertEqual(self.perform(stop=True), 0)
        progress = json.loads((self.run / 'update-progress.json').read_text())
        self.assertEqual(progress['state'], 'done')
        self.assertEqual(next(s['state'] for s in progress['steps'] if s['id'] == 'start'), 'skipped')
        self.assertEqual(self.exec_calls, [])
        self.assertEqual(json.loads((self.runtime / 'PAYLOAD.json').read_text())['version'], '1.8.0')
        self.assertFalse((self.run / 'app.json').exists())

    def test_interrupted_update_refuses_to_start_and_reports_how_to_repair(self):
        with mock.patch.dict(os.environ, {'TEST_CARRY_INTERRUPT': '1'}):
            self.assertEqual(self.perform(), 1)
        progress = json.loads((self.run / 'update-progress.json').read_text())
        self.assertEqual(progress['state'], 'failed')
        self.assertEqual(progress['message'], 'The update was interrupted. Qorqbot cannot start until it is repaired. '
                         'Run ./qorqbot update --recover in the Qorqbot folder.')
        self.assertEqual(next(s['state'] for s in progress['steps'] if s['id'] == 'database'), 'failed')
        self.assertEqual(self.exec_calls, [])
        self.assertFalse((self.run / 'app.json').exists())
        with self.assertRaises(RuntimeError):
            native_launch.require_completed_update(self.root)

    def test_invalid_request_uses_saved_port_and_starts_without_update(self):
        self.write_request({**self.request, 'format': 9})
        (self.run / 'port').write_text(str(self.port))
        self.assertEqual(self.perform(), 0)
        command = str(self.root / 'qorqbot')
        self.assertEqual(self.exec_calls, [(command, [command, 'start', '--port', str(self.port), '--no-open'])])
        self.assertEqual(len(list(self.run.glob('update-request.refused-*.json'))), 1)
        self.assertFalse((self.run / 'app.json').exists())


class StatusServerTests(RootCase):
    def test_all_answers_host_validation_and_shutdown(self):
        progress = native_update.Progress(before='1.7.0', version='1.8.0')
        server, thread = native_update.status_server(self.port, progress)
        try:
            status, headers, body = get(self.port, '/api/root/app-update')
            self.assertEqual((status, headers['Cache-Control']), (200, 'no-store'))
            self.assertEqual(json.loads(body), {'status': 'ok', 'data': {'supported': True, 'phase': 'installing',
                                                                         'install': progress.value}})
            self.assertEqual(get(self.port, '/health/live')[0], 503)
            self.assertEqual(get(self.port, '/health/ready')[0], 503)
            status, _, body = get(self.port, '/api/something')
            self.assertEqual(status, 503)
            self.assertEqual(json.loads(body), {'status': 'error', 'error': {'code': 'updating',
                             'message': 'Qorqbot is updating.', 'retryable': True}})
            status, _, body = get(self.port, '/anything')
            self.assertEqual(status, 200)
            self.assertIn(b'<title>Qorqbot is updating</title>', body)
            self.assertEqual(get(self.port, '/', host=f'localhost:{self.port}')[0], 200)
            self.assertEqual(get(self.port, '/', host=f'wrong.example:{self.port}')[0], 403)
            self.assertEqual(get(self.port, '/', method='POST')[0], 503)
            self.assertEqual(get(self.port, '/', method='PATCH')[0], 503)
        finally:
            server.shutdown()
            server.server_close()
            thread.join()
        with socket.socket() as probe:
            self.assertNotEqual(probe.connect_ex(('127.0.0.1', self.port)), 0)


if __name__ == '__main__':
    unittest.main()
