"""The launcher starts the service again when it exits with the restart code, and ends on any other exit as before.

    python3.12 -m unittest discover -s tools/distribution/tests -p 'test_native_launch_restart.py' -v

A stand-in child answers readiness requests on the port until the launcher has said it is running, then exits with the
next code of its list.
"""
import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import signal
import socket
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import native_launch  # noqa: E402

IDENTITY = {'boot': 'boot-1', 'start': '1'}

CHILD = r'''
import http.server, json, sys, time
from pathlib import Path
codes, starts, output = Path(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[3])
started = json.loads(starts.read_text()) if starts.exists() else []
started.append(sys.argv[4:])
starts.write_text(json.dumps(started))
code = json.loads(codes.read_text())[len(started) - 1]
class Ready(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200); self.end_headers()
    def log_message(self, *args):
        pass
server = http.server.HTTPServer(('127.0.0.1', int(sys.argv[4])), Ready)
server.timeout = 0.05
# Every request is answered until the launcher has said this start is running: on a slow runner the launcher can give
# up on a request this child already answered, and asks again.
deadline = time.monotonic() + 60
while output.read_text().count('running at') < len(started) and time.monotonic() < deadline:
    server.handle_request()
server.server_close()
sys.exit(code)
'''


class Output(io.StringIO):
    """What the launcher prints, also copied to a file, from which the stand-in child learns that it was seen running."""

    def __init__(self, path):
        super().__init__()
        self.path = path
        path.write_text('')

    def write(self, text):
        with self.path.open('a') as copy:
            copy.write(text)
        return super().write(text)


def free_port():
    with socket.socket() as probe:
        probe.bind(('127.0.0.1', 0))
        return probe.getsockname()[1]


class RestartTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix='rs-')).resolve()
        self.addCleanup(shutil.rmtree, self.root, True)
        handlers = signal.getsignal(signal.SIGTERM), signal.getsignal(signal.SIGINT)
        self.addCleanup(signal.signal, signal.SIGINT, handlers[1])
        self.addCleanup(signal.signal, signal.SIGTERM, handlers[0])
        self.state = self.root / 'app.json'
        self.port = free_port()

    def run_child(self, codes):
        (self.root / 'codes.json').write_text(json.dumps(codes))
        output = Output(self.root / 'output.txt')
        argv = [sys.executable, '-I', '-c', CHILD, self.root / 'codes.json', self.root / 'starts.json', output.path,
                str(self.port)]
        states = []
        real_save = native_launch.save_json
        def save(path, value):
            states.append(value)
            real_save(path, value)
        native_launch.save_json, saved = save, native_launch.save_json
        self.addCleanup(setattr, native_launch, 'save_json', saved)
        # The launcher's own identity is a stand-in: on macOS it is read with an installation's completed Python
        # environment, which the source tree does not have.
        try:
            with (self.root / 'application.log').open('ab') as log, contextlib.redirect_stdout(output), \
                    mock.patch.object(native_launch, 'identity', return_value=IDENTITY):
                code = native_launch.run_service(argv, env=dict(os.environ), cwd=self.root, log=log,
                                                 state=self.state, url=f'http://127.0.0.1:{self.port}', show=False)
        except RuntimeError as error:
            # The stand-in child writes its own errors to the log, which says why it ended early.
            self.fail(f"{error}\n{(self.root / 'application.log').read_text(errors='replace')}")
        starts = json.loads((self.root / 'starts.json').read_text())
        return code, starts, states, output.getvalue()

    def test_the_restart_code_starts_the_same_child_again(self):
        code, starts, states, output = self.run_child([native_launch.RESTART, native_launch.RESTART, 0])
        self.assertEqual(code, 0)
        self.assertEqual(starts, [[str(self.port)]] * 3)
        # One record of this launcher for the whole run, removed at the end.
        self.assertEqual([(state['pid'], state['identity']) for state in states], [(os.getpid(), IDENTITY)])
        self.assertFalse(self.state.exists())
        self.assertEqual(output.count('Qorqbot restarted and is running at'), 2)
        self.assertEqual(output.count('Press Ctrl+C to stop it.'), 1)

    def test_zero_ends_the_run(self):
        code, starts, _, _ = self.run_child([0])
        self.assertEqual((code, len(starts)), (0, 1))

    def test_one_ends_the_run_with_one(self):
        code, starts, _, _ = self.run_child([native_launch.RESTART, 1])
        self.assertEqual((code, len(starts)), (1, 2))

    def test_the_code_is_ex_tempfail(self):
        self.assertEqual(native_launch.RESTART, 75)


if __name__ == '__main__':
    unittest.main()
