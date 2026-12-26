"""The host worker lives in the service: it holds the host lock while it runs, runs each job at its cadence, keeps going when a
pass fails, and without it the hooks bootstrap synchronously."""
from concurrent.futures import Future
import hashlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
from types import SimpleNamespace as NS
import unittest
from unittest import mock

import no_real_clients  # noqa: F401 - before every product import
from qorqut_agentic.behavior.instructions import from_catalog
sys.path.insert(0, str(Path(__file__).parent))

from test_extension_runtime import EXAMPLE, RuntimeCase  # noqa: E402

from qorqut.bootstrap import handoff, recovery
from qorqut.bootstrap.claude_session import run
from qorqut.bootstrap.handoff_worker import AgentWorker, HandoffWork

SESSION = '00000000-0000-4000-8000-000000000001'


def wait_for(condition, timeout=5):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(.01)
    return condition()


class Work:
    """A stand-in for the passes: counts ticks and can be made to fail."""
    def __init__(self, fail=0):
        self.ticks, self.fail = 0, fail
        self.pool = NS(shutdown=mock.Mock())

    def tick(self):
        self.ticks += 1
        if self.ticks <= self.fail:
            raise RuntimeError('a pass failed')


class WorkerLifetimeTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()

    def worker(self, work=None, **options):
        worker = AgentWorker({'root': str(self.root)}, work=work or Work(), interval=.01, retry=.02, **options)
        self.addCleanup(worker.stop)
        return worker

    def test_the_lock_is_held_from_start_until_stop_and_hooks_see_it(self):
        worker = self.worker()
        self.assertFalse(handoff.running(self.root))
        worker.start()
        self.assertTrue(handoff.running(self.root))  # a hook started now finds the worker
        self.assertTrue(worker.holding)
        worker.stop()
        self.assertFalse(handoff.running(self.root))
        self.assertFalse(worker.holding)

    def test_it_ticks_until_stopped_and_stop_is_a_void_stop(self):
        work = Work()
        worker = self.worker(work).start()
        self.assertTrue(wait_for(lambda: work.ticks >= 3))
        self.assertIsNone(worker.stop(timeout=5))
        count = work.ticks
        time.sleep(.05)
        self.assertEqual(work.ticks, count)
        work.pool.shutdown.assert_called_once_with(wait=False, cancel_futures=True)

    def test_a_failing_pass_is_logged_and_the_worker_goes_on(self):
        work = Work(fail=3)
        worker = self.worker(work)
        with self.assertLogs('qorqut.bootstrap.handoff_worker', 'WARNING') as logs:
            worker.start()
            self.assertTrue(wait_for(lambda: work.ticks >= 6))
        self.assertEqual(worker.failures, 3)
        self.assertEqual(len(logs.records), 1)  # logged once a minute at most
        self.assertTrue(worker.thread.is_alive())
        worker.stop()

    def test_a_lock_held_by_an_earlier_supervisor_is_waited_for_and_then_taken(self):
        work = Work()
        path = self.root / 'state' / f'supervisor-{__import__("socket").gethostname()}.lock'
        path.parent.mkdir(parents=True)
        from qorqut_system import locks
        other = locks.open_lock(path.parent, path.name)
        other.acquire(wait=False)
        worker = self.worker(work).start()
        self.assertFalse(worker.holding)
        time.sleep(.1)
        self.assertEqual(work.ticks, 0)  # nothing runs beside the other holder
        other.close()
        self.assertTrue(wait_for(lambda: worker.holding and work.ticks >= 1))
        worker.stop()

    def test_stop_before_start_and_twice_is_harmless_and_it_can_start_again(self):
        worker = self.worker()
        worker.stop()
        worker.start()
        worker.stop()
        worker.stop()
        worker.start()
        self.assertTrue(handoff.running(self.root))
        worker.stop()
        self.assertFalse(handoff.running(self.root))

    def test_a_pass_that_never_returns_is_reported_by_the_stop(self):
        gate = threading.Event()
        work = Work()
        work.tick = lambda: gate.wait(5)
        worker = self.worker(work).start()
        self.addCleanup(gate.set)
        with self.assertRaises(TimeoutError):
            worker.stop(timeout=.05)
        gate.set()
        worker.stop()


class CadenceTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        (self.root / 'state').mkdir()
        self.work = HandoffWork({'root': str(self.root)}, alive=lambda _: True)
        self.addCleanup(self.work.pool.shutdown)
        self.calls = []
        for name in ('reconcile_followups', 'seed_context_recovery'):
            setattr(self.work, name, lambda name=name: self.calls.append(name))
        self.work.sweep = NS(run=lambda: self.calls.append('sweep'))

    def test_the_documented_cadences(self):
        self.assertEqual((HandoffWork.SLOW, HandoffWork.MAINTENANCE), (2, 300))
        self.assertEqual(AgentWorker.INTERVAL, .25)

    def test_slow_jobs_run_once_per_period_and_the_first_pass_runs_everything(self):
        with mock.patch('qorqut.release_worker.reference_targets.reconcile') as reconcile:
            self.work.tick()
            self.work.pool.shutdown(wait=True)
            self.assertEqual(sorted(self.calls), ['reconcile_followups', 'seed_context_recovery', 'sweep'])
            reconcile.assert_called_once_with(self.work.config, retire_exited=True)
        self.calls.clear()
        self.work.tick()
        self.assertEqual(self.calls, [])  # nothing is due yet
        self.work.context_check_at = self.work.followup_at = 0
        self.work.tick()
        self.assertEqual(sorted(self.calls), ['reconcile_followups', 'seed_context_recovery'])  # maintenance is not repeated

    def test_the_request_slots_are_looked_at_on_every_pass(self):
        directory = self.root / 'state/agent-recovery'
        directory.mkdir(parents=True)
        self.work.context_check_at = self.work.followup_at = self.work.reference_check_at = self.work.sweep_at = float('inf')
        listed = []
        original = Path.glob
        with mock.patch.object(Path, 'glob', autospec=True, side_effect=lambda self, pattern: (listed.append(self), original(self, pattern))[1]):
            self.work.tick()
            self.work.tick()
        self.assertEqual(listed.count(directory), 2)


class SeedingTests(unittest.TestCase):
    def test_a_failed_hook_of_a_live_session_is_offered_again(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory).resolve()
            root, workspace = base / 'installation', base / 'workspace'
            path = workspace / '.qorqut/registration.json'
            path.parent.mkdir(parents=True)
            registration = {'schema_version': 1, 'registration_id': 'reg', 'agent_id': 'agent', 'workspace': str(workspace),
                            'service_url': 'http://127.0.0.1:1', 'credential_file': '.qorqut/credential'}
            path.write_text(json.dumps(registration))
            native = {'registration_id': 'reg', 'session_id': SESSION, 'owner': '10:1', 'runtime': 'codex'}
            (path.parent / 'native-binding.json').write_text(json.dumps(native))
            (root / 'state/agent-supervisor').mkdir(parents=True)
            (root / 'state/agent-supervisor/reg.json').write_text(json.dumps({**native, 'generation': 1, 'desired_state': 'running',
                'registration_path': str(path)}))
            recovery.record(registration, SESSION, 'codex', 'bootstrap_pending', owner='10:1')
            work = HandoffWork({'root': str(root)}, alive=lambda owner: owner == '10:1')
            work.pool.shutdown()
            work.seed_context_recovery()
            pending = json.loads((root / 'state/agent-recovery' / f'reg-{SESSION}.json').read_text())
            self.assertTrue(pending['request_id'])
            self.assertEqual(pending['bootstrap_body']['event'], 'prompt')


class HooksWithAndWithoutTheWorkerTests(unittest.TestCase):
    """The hook uses the worker when the service holds the lock and bootstraps itself when it does not, for both clients."""
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        base = Path(temporary.name).resolve()
        self.root, self.workspace = base / 'installation', base / 'workspace'
        self.path = self.workspace / '.qorqut/registration.json'
        self.path.parent.mkdir(parents=True)
        self.registration = {'schema_version': 1, 'registration_id': 'reg', 'agent_id': 'agent', 'workspace': str(self.workspace),
                             'service_url': 'http://127.0.0.1:1', 'credential_file': '.qorqut/credential'}
        self.path.write_text(json.dumps(self.registration))
        root = (Path(__file__).resolve().parents[3]
                / 'qorqut-agentic/src/qorqut_agentic/resources/defaults/operations/runtime-instructions')
        self.instructions = from_catalog(lambda name: (root / name).read_text())
        (self.path.parent / 'runtime-instructions.json').write_bytes(self.instructions.bytes())
        self.addCleanup(mock.patch.stopall)
        for target, value in (
                ('qorqut.installation.installation_config', mock.Mock(return_value={'root': str(self.root)})),
                ('qorqut.bootstrap.handoff.installation_config', mock.Mock(return_value={'root': str(self.root)})),
                ('qorqut.bootstrap.binding.installation_config', mock.Mock(return_value={'root': str(self.root)})),
                ('qorqut.bootstrap.handoff.HOOK_WAIT', .05),
                ('qorqut.bootstrap.claude_session.snapshot_transcript', mock.Mock())):
            mock.patch(target, value).start()

    def native(self, runtime):
        native = {'registration_id': 'reg', 'session_id': SESSION, 'owner': '10:1', 'runtime': runtime}
        (self.path.parent / 'native-binding.json').write_text(json.dumps(native))
        mock.patch('qorqut.bootstrap.native_binding.attest', mock.Mock(side_effect=lambda *_: dict(native))).start()
        return native

    def hook(self, runtime, client):
        stream = io.StringIO()
        run({'hook_event_name': 'UserPromptSubmit', 'session_id': SESSION, 'prompt': 'hi'}, self.path, stream=stream,
            diagnostics=io.StringIO(), runtime=runtime, client_factory=lambda _registration: client)
        return stream.getvalue()

    def response(self, **extra):
        return {'ready': True, 'effective_config_id': 'config-1', 'agentic_catalog_revision': 'r', 'refresh_required': False, **extra}

    def test_without_the_worker_the_hook_bootstraps_itself_and_leaves_nothing_behind(self):
        for runtime in ('claude-code', 'codex'):
            native = self.native(runtime)
            posts = []
            client = NS(post=lambda route, body: (posts.append(route), self.response())[1])
            self.assertFalse(handoff.running(self.root))
            self.hook(runtime, client)
            self.assertEqual(posts, ['/api/agent/bootstrap'], runtime)
            self.assertFalse((self.root / 'state/agent-recovery' / f"reg-{native['session_id']}.json").exists(), runtime)

    def test_without_the_worker_a_response_with_a_binding_is_recorded_for_the_service(self):
        self.native('codex')
        client = NS(post=lambda route, body: self.response(inbox_generation=4))
        self.hook('codex', client)
        binding = json.loads((self.root / 'state/agent-supervisor/reg.json').read_text())
        self.assertEqual((binding['generation'], binding['session_id']), (4, SESSION))
        self.assertFalse((self.root / 'state/agent-recovery' / f'reg-{SESSION}.json').exists())

    def test_with_the_worker_the_hook_waits_for_it_at_most_the_hook_wait(self):
        worker = AgentWorker({'root': str(self.root)}, work=Work(), interval=.01)
        self.addCleanup(worker.stop)
        worker.start()
        self.assertTrue(handoff.running(self.root))
        for runtime in ('claude-code', 'codex'):
            self.native(runtime)
            unused = NS(post=mock.Mock(side_effect=AssertionError('the hook must hand the bootstrap to the worker')))
            with mock.patch('qorqut.bootstrap.catalog_revision.open_observer') as observer:
                observer.return_value.__enter__.return_value = NS(hint=lambda: 'r', observe=lambda: 'r')
                output = self.hook(runtime, unused)
            self.assertIn(self.instructions.render('startup-pending').strip(), output, runtime)
            self.assertTrue((self.root / 'state/agent-recovery' / f'reg-{SESSION}.json').exists(), runtime)  # the worker's request
            (self.root / 'state/agent-recovery' / f'reg-{SESSION}.json').unlink()


class WorkerInTheServiceTests(RuntimeCase):
    """A real start of the service on a server installation runs the worker, in the lifetime's order, and its stop releases it."""
    FOLDER = EXAMPLE

    def test_the_service_starts_the_worker_with_the_lock_and_stops_it(self):
        from qorqut.service.main import assemble
        root = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(__import__('shutil').rmtree, root, True)
        configuration = root / 'installation.json'
        configuration.write_text(json.dumps({'format': 1, 'root': str(root)}))
        with mock.patch.dict(os.environ, {'QORQUT_INSTALLATION_CONFIG': str(configuration)}):
            app = assemble(self.export, paths=self.paths, origins=['http://127.0.0.1:1'], endpoint='http://127.0.0.1:1/mcp',
                           nightly_maintenance=None)
        runtime = app.state.runtime
        self.assertIsInstance(runtime.agent_worker, AgentWorker)
        self.assertFalse(handoff.running(root))
        runtime.start()
        self.addCleanup(runtime.stop)
        self.assertTrue(handoff.running(root))  # hooks now hand their bootstrap to the service
        names = [step.name for step in runtime.lifetime().steps]
        self.assertIn('agent_worker', names)
        self.assertEqual(runtime.lifetime().stop_order[:4], ('recovery_admin', 'maintenance_capture', 'recovery_settler', 'agent_worker'))
        self.assertNotIn('agent_worker', runtime.recovery_quiescer.required)
        self.assertTrue(runtime.agent_worker.thread.is_alive())
        runtime.stop()
        self.assertFalse(handoff.running(root))
        self.assertIsNone(runtime.agent_worker.thread)

    def test_a_service_without_an_installation_configuration_has_no_worker(self):
        from qorqut.service.main import assemble
        with mock.patch.dict(os.environ):
            os.environ.pop('QORQUT_INSTALLATION_CONFIG', None)
            app = assemble(self.export, paths=self.paths, origins=['http://127.0.0.1:1'], endpoint='http://127.0.0.1:1/mcp',
                           nightly_maintenance=None)
        self.assertIsNone(app.state.runtime.agent_worker)
        steps = {step.name: step for step in app.state.runtime.lifetime().steps}
        self.assertFalse(steps['agent_worker'].installed)


if __name__ == '__main__':
    unittest.main()
