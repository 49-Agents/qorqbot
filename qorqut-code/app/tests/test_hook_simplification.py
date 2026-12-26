"""Synthetic hook I/O."""
from concurrent.futures import ThreadPoolExecutor
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch
from uuid import uuid4

from qorqut.bootstrap import activity_hook as hook
from qorqut_system import locks, private_files


class HookTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.workspace = Path(temporary.name).resolve()
        self.registration = {'schema_version': 1, 'workspace': str(self.workspace),
            'registration_id': str(uuid4()), 'agent_id': str(uuid4()),
            'service_url': 'http://127.0.0.1:1', 'credential_file': '.qorqut/credential'}
        self.path = self.workspace / '.qorqut/registration.json'
        private_files.make_private_directory(self.path.parent)
        self.path.write_text(json.dumps(self.registration))
        self.session = str(uuid4())
        self.event = {'hook_event_name': 'PostToolUse', 'session_id': self.session,
                      'cwd': str(self.workspace), 'tool_use_id': 'call-1'}
        self.policy = NS(activity_reminder_due=lambda **_: False,
                         from_prepared=lambda _: None, completion_wrapper=lambda _, text: text)
        self.addCleanup(patch.stopall)
        patch.object(hook, 'session_owner', return_value='123:456').start()
        patch.object(hook, 'agentic_policy', return_value=self.policy).start()

    def test_real_module_entry_does_not_import_preparation(self):
        code = ("import runpy,sys; runpy.run_module('qorqut.bootstrap.activity_hook',run_name='__main__'); "
                "assert 'qorqut.bootstrap.preparation' not in sys.modules")
        result = subprocess.run([sys.executable, '-B', '-c', code, '--registration', str(self.path),
                                 '--runtime', 'codex'], input=json.dumps({'hook_event_name': 'diagnostic_noop'}),
                                text=True, capture_output=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), {})

    def answer(self, tool, payload, *, runtime='claude-code', event='PostToolUse', **tool_input):
        """What the hook prints for one Qorqut call that answered ``payload``, and whether it asked the service anything."""
        called = {**self.event, 'hook_event_name': event, 'tool_name': 'mcp__qorqut__' + tool, 'tool_input': tool_input,
                  'tool_response': [{'type': 'text', 'text': json.dumps(payload)}]}
        printed = io.StringIO()
        with patch.object(sys, 'argv', ['hook', '--registration', str(self.path), '--runtime', runtime]), \
                patch.object(sys, 'stdin', io.StringIO(json.dumps(called))), patch.object(sys, 'stdout', printed), \
                patch.object(hook, 'checkpoint_post', return_value={'result': None}) as post:
            hook.main()
        return json.loads(printed.getvalue() or '{}'), post.called

    def test_only_the_handoff_that_closes_its_conversation_ends_the_turn_and_no_call_asks_the_service(self):
        filed = lambda closes: {'status': 'ok', 'data': {'filed': True, 'closes_conversation': closes}}
        batch = lambda result: {'status': 'ok', 'data': {'results': [
            {'operation': 'tasks_get', 'state': 'returned', 'result': {'status': 'ok', 'data': {'title': 'A Task'}}},
            {'operation': hook.HANDOFF, 'state': 'returned', 'result': result}]}}
        operations = {'operations': [{'operation': 'tasks_get'}, {'operation': hook.HANDOFF}]}
        ended = ({'continue': False, 'stopReason': 'Handoff filed'}, False)
        self.assertEqual(self.answer(hook.HANDOFF, filed(True)), ended)
        self.assertEqual(self.answer('operations_batch', batch(filed(True)), **operations), ended)
        refused = {'status': 'error', 'data': None, 'error': {'code': 'validation_error'}}
        for name, said in {
                'not asked for': self.answer(hook.HANDOFF, filed(False)),
                'refused': self.answer(hook.HANDOFF, refused, event='PostToolUseFailure'),
                'refused in a batch': self.answer('operations_batch', batch(refused), **operations),
                'another tool': self.answer('tasks_get', filed(True)),
                'Codex goes on': self.answer(hook.HANDOFF, filed(True), runtime='codex')}.items():
            with self.subTest(name):
                self.assertNotIn('continue', said[0])
                self.assertFalse(said[1])

    def test_record_stores_the_tool_activity(self):
        self.assertEqual(hook.record(self.event, self.path, 'codex'), {})
        activity = hook.read_activity(self.workspace / '.qorqut/activity' / (self.session + '.json'))
        self.assertEqual(activity['genuine_tool_activity']['tool_id'], 'call-1')

    def test_concurrent_activity_updates_serialize_without_losing_sequence(self):
        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(lambda index: hook.record({**self.event, 'tool_use_id': f'call-{index}'},
                          self.path, 'codex', now=index), range(32)))
        path = self.workspace / '.qorqut/activity' / (self.session + '.json')
        before = hook.read_activity(path)
        hook.record(self.event, self.path, 'codex')
        after = hook.read_activity(path)
        self.assertGreater(after['sequence'], before['sequence'])
        self.assertEqual(after['state'], 'running')
        self.assertEqual(after['genuine_tool_activity']['tool_id'], 'call-1')

    def checkpoint(self):
        turn = str(uuid4())
        event = {**self.event, 'hook_event_name': 'Stop', 'turn_id': turn, 'stop_hook_active': False}
        value = {'sequence': 1, 'checkpoint': {'protocol': 1, 'turn_id': turn, 'root_turn_id': turn}}
        path = self.workspace / '.qorqut/activity' / (self.session + '.json')
        private_files.make_private_directory(path.parent)
        hook.write_state(path, value)
        return event, value, path

    def test_checkpoint_network_does_not_lock_or_overwrite_new_activity(self):
        event, value, path = self.checkpoint()
        def post(registration, body):
            with path.with_suffix('.lock').open() as lock, locks.held(lock, wait=False):
                pass                    # the network wait does not hold the activity lock: it is free here and fails at once if not
            self.assertTrue(hook.checkpoint_receipt(path.with_suffix('.checkpoint.json'))['claim_id'])
            hook.record(self.event, self.path, 'codex')
            return {'state': 'checked', 'correction': 'Older completion suggestion'}
        self.assertEqual(hook.checkpoint_stop(event, self.registration, path, value, post=post), {})
        latest = hook.read_activity(path)
        self.assertGreater(latest['sequence'], 1)
        self.assertEqual(latest['state'], 'running')
        self.assertNotIn('continuation', latest.get('checkpoint', {}))

    def test_checkpoint_spends_one_correction_and_keeps_its_receipt(self):
        event, value, path = self.checkpoint()
        requests = []
        def post(registration, body):
            requests.append(body)
            return {'state': 'checked', 'correction': 'Record completion' if body['allow_correction'] else None}
        result = hook.checkpoint_stop(event, self.registration, path, value, post=post)
        self.assertEqual(result, {'decision': 'block', 'reason': 'Record completion'})
        receipt = hook.checkpoint_receipt(path.with_suffix('.checkpoint.json'))
        self.assertEqual(hook.checkpoint_stop(event, self.registration, path, value, post=post), {})
        self.assertTrue(requests[0]['allow_correction'])
        self.assertFalse(requests[1]['allow_correction'])
        self.assertEqual(hook.checkpoint_receipt(path.with_suffix('.checkpoint.json'))['claim_id'], receipt['claim_id'])


if __name__ == '__main__':
    unittest.main()
