"""The handoff state stays bounded: a pass reads only the slots of current bindings, old slots and dead owners' episodes are
cleaned up, and the synchronous hook path leaves no pending repair that nobody would service."""
import hashlib
import json
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace as NS
import unittest
from unittest import mock

from qorqut.bootstrap import handoff, recovery
from qorqut.bootstrap.claude_session import handle_hook
from qorqut.bootstrap.handoff_worker import HandoffWork

LIVE, DEAD = '10:1', '20:2'
BIG = 'x' * 20000


def alive(owner):
    return owner == LIVE


class HandoffBoundsTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        base = Path(temporary.name).resolve()
        self.root, self.workspace = base / 'installation', base / 'workspace'
        self.path = self.workspace / '.qorqut/registration.json'
        self.path.parent.mkdir(parents=True)
        self.registration = {'schema_version': 1, 'registration_id': 'reg', 'agent_id': 'agent',
                             'workspace': str(self.workspace), 'service_url': 'http://127.0.0.1:1',
                             'credential_file': '.qorqut/credential'}
        self.path.write_text(json.dumps(self.registration))
        self.context = self.root / 'state/agent-context'
        self.context.mkdir(parents=True)

    def slot(self, session, owner=DEAD, consumed=True, age=0, **extra):
        item = {'registration_id': 'reg', 'session_id': session, 'owner': owner, 'runtime': 'codex',
                'registration_path': str(self.path), 'request_id': session, 'consumed': consumed, 'response': {'pad': BIG}, **extra}
        path = handoff.result_path(self.root, item)
        path.write_text(json.dumps(item))
        if age:
            import os
            os.utime(path, (time.time() - age, time.time() - age))
        return path

    def bind(self, session, owner=LIVE):
        directory = self.root / 'state/agent-supervisor'
        directory.mkdir(parents=True, exist_ok=True)
        (directory / 'reg.json').write_text(json.dumps({'registration_id': 'reg', 'session_id': session, 'owner': owner,
            'runtime': 'codex', 'generation': 1, 'desired_state': 'running', 'registration_path': str(self.path)}))

    def episode(self, session, owner, *, told=True):
        episode = recovery.record(self.registration, session, 'codex', 'bootstrap_pending', owner=owner)
        if told:
            recovery.mark_told(self.registration, session)
        return episode

    # Bounded scan

    def test_scan_ignores_a_thousand_stale_slots(self):
        for number in range(1200):
            self.slot(f'old-{number}')
        current = self.slot('current', owner=LIVE, consumed=False, response={'inbox_available': True})
        self.bind('current')
        supervisor = HandoffWork({'root': str(self.root)}, alive=alive)
        self.addCleanup(supervisor.pool.shutdown)
        reads = []
        original = handoff.read
        with mock.patch.object(handoff, 'read', side_effect=lambda path: (reads.append(path), original(path))[1]):
            started = time.process_time()
            supervisor.reconcile_followups()
            spent = time.process_time() - started
        self.assertEqual(set(reads), {current})
        self.assertLess(spent, .25)

    def test_unchanged_slot_is_not_read_again_but_a_late_episode_is_noticed(self):
        current = self.slot('current', owner=LIVE, consumed=False, response={'inbox_available': True, 'inbox_generation': 3})
        self.bind('current')
        supervisor = HandoffWork({'root': str(self.root)}, alive=alive)
        self.addCleanup(supervisor.pool.shutdown)
        reads = []
        original = handoff.read
        with mock.patch.object(handoff, 'read', side_effect=lambda path: (reads.append(path), original(path))[1]):
            supervisor.reconcile_followups()
            supervisor.reconcile_followups()  # no episode yet: looked at again
            self.assertEqual(reads.count(current), 2)
            self.episode('current', LIVE, told=False)
            supervisor.reconcile_followups()  # the session was never shown this failure: no wake for it
            self.assertNotIn('wake_queued', original(current))
            self.episode('current', LIVE)
            supervisor.reconcile_followups()  # queues the wake and records it in the slot
            self.assertTrue(original(current)['wake_queued'])
            reads.clear()
            supervisor.reconcile_followups()  # sees wake_queued
            supervisor.reconcile_followups()  # unchanged since then: not read
            self.assertEqual(reads.count(current), 1)

    # The recovery wake is sent only when the session does not hold the repaired setup

    def wake_case(self, receipt=None, event='startup', **response):
        slot = self.slot('current', owner=LIVE, consumed=False, event=event,
                         response={'inbox_available': True, 'inbox_generation': 3, 'effective_config_id': 'cfg-1', **response})
        self.bind('current')
        self.episode('current', LIVE)
        if receipt is not None:
            from qorqut.bootstrap.client import receipt_path
            path = receipt_path(self.registration, receipt.pop('for', 'current'))
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps({'registration_id': 'reg', 'session_id': 'current', **receipt}))
        supervisor = HandoffWork({'root': str(self.root)}, alive=alive)
        self.addCleanup(supervisor.pool.shutdown)
        return slot, supervisor

    def test_a_matching_receipt_skips_the_wake_and_keeps_the_episode(self):
        slot, supervisor = self.wake_case({'effective_config_id': 'cfg-1'})
        with mock.patch.object(handoff, 'queue') as queue:
            supervisor.reconcile_followups()
        queue.assert_not_called()
        self.assertTrue(handoff.read(slot)['wake_skipped'])
        self.assertTrue(recovery.read(self.registration, 'current'))

    def test_another_receipt_or_none_still_sends_the_wake(self):
        for receipt in ({'effective_config_id': 'cfg-0'}, {'effective_config_id': 'cfg-1', 'session_id': 'other'},
                        {'effective_config_id': 'cfg-1', 'registration_id': 'other'}, {}, None):
            with self.subTest(receipt=receipt):
                slot, supervisor = self.wake_case(receipt)
                with mock.patch.object(handoff, 'queue') as queue:
                    supervisor.reconcile_followups()
                self.assertEqual(queue.call_args.args[2], '/api/agent/inbox/recovery')
                self.assertTrue(handoff.read(slot)['wake_queued'])
                self.assertNotIn('wake_skipped', handoff.read(slot))
        for kwargs in ({'effective_config_id': None}, {'event': 'compact'}, {'event': None}):
            slot, supervisor = self.wake_case({'effective_config_id': 'cfg-1'}, **kwargs)
            with mock.patch.object(handoff, 'queue') as queue:
                supervisor.reconcile_followups()
            queue.assert_called_once()

    def test_a_later_pass_does_not_wake_a_skipped_slot(self):
        slot, supervisor = self.wake_case({'effective_config_id': 'cfg-1'})
        with mock.patch.object(handoff, 'queue') as queue:
            supervisor.reconcile_followups()
            recovery.record(self.registration, 'current', 'codex', 'bootstrap_pending', owner=LIVE)
            supervisor.slot_seen.clear()
            supervisor.reconcile_followups()
        queue.assert_not_called()

    # Cleanup

    def sweep(self):
        return handoff.ContextSweep(self.root, alive).run()

    def test_sweep_never_removes_an_unconsumed_slot_of_a_live_owner(self):
        old = self.slot('a', owner=LIVE, consumed=False, age=3 * 86400)
        young = self.slot('b', owner=LIVE, consumed=False)
        self.assertEqual(self.sweep(), 0)
        self.assertTrue(old.exists() and young.exists())

    def test_sweep_removes_consumed_slots_of_dead_owners_and_day_old_slots(self):
        keep = [self.slot('live-young', owner=LIVE, consumed=True), self.slot('dead-unconsumed', consumed=False),
                self.slot('live-unconsumed', owner=LIVE, consumed=False)]
        drop = [self.slot('dead-consumed'), self.slot('live-old-consumed', owner=LIVE, consumed=True, age=90000),
                self.slot('dead-old-unconsumed', consumed=False, age=90000)]
        self.assertEqual(self.sweep(), 3)
        self.assertTrue(all(path.exists() for path in keep))
        self.assertFalse(any(path.exists() for path in drop))

    def test_backlog_is_cleaned_in_one_pass_and_repeats_are_cheap(self):
        for number in range(1000):
            self.slot(f'old-{number}')
        sweep = handoff.ContextSweep(self.root, alive)
        self.assertEqual(sweep.run(), 1000)
        self.assertEqual(list(self.context.glob('*.json')), [])
        self.assertEqual(sweep.run(), 0)
        self.assertEqual(sweep.known, {})

    def test_repeated_pass_does_not_reread_a_remembered_slot(self):
        self.slot('a', owner=LIVE, consumed=True)
        sweep = handoff.ContextSweep(self.root, alive)
        sweep.run()
        with mock.patch.object(handoff, 'read', side_effect=AssertionError('reread')):
            self.assertEqual(sweep.run(), 0)

    def test_slot_changed_after_the_verdict_is_kept(self):
        path = self.slot('a')
        sweep = handoff.ContextSweep(self.root, alive)
        summary = sweep._summary(path)
        signature = (path.stat().st_mtime_ns, path.stat().st_size)
        path.write_text(json.dumps({**json.loads(path.read_text()), 'consumed': False, 'owner': LIVE}))
        self.assertFalse(sweep._delete(path, signature, summary))
        self.assertTrue(path.exists())

    def test_stale_episodes_of_dead_owners_are_closed_and_live_ones_kept(self):
        self.episode('gone', DEAD)
        self.episode('running', LIVE)
        self.episode('unknown', None)
        self.bind('running')
        self.sweep()
        self.assertIsNone(recovery.read(self.registration, 'gone'))
        self.assertIsNotNone(recovery.read(self.registration, 'running'))
        self.assertIsNotNone(recovery.read(self.registration, 'unknown'))

    def test_deleting_a_dead_slot_closes_its_sessions_episode_without_a_binding(self):
        self.episode('gone', DEAD)
        self.slot('gone')
        self.sweep()
        self.assertIsNone(recovery.read(self.registration, 'gone'))

    def test_removed_workspace_is_not_recreated(self):
        self.slot('gone')
        import shutil
        shutil.rmtree(self.workspace)
        self.assertEqual(self.sweep(), 1)
        self.assertFalse(self.workspace.exists())

    def test_supervisor_schedules_the_sweep_at_start_and_every_five_minutes(self):
        supervisor = HandoffWork({'root': str(self.root)}, alive=alive)
        self.addCleanup(supervisor.pool.shutdown)
        supervisor.context_check_at = supervisor.reference_check_at = supervisor.followup_at = float('inf')
        self.slot('old')
        supervisor.tick()
        supervisor.sweep_future.result(timeout=5)
        self.assertEqual(list(self.context.glob('*.json')), [])
        self.assertGreater(supervisor.sweep_at, time.monotonic() + 290)

    # Pending leak

    def hook(self, response):
        native = {'registration_id': 'reg', 'session_id': '00000000-0000-4000-8000-000000000001', 'owner': LIVE,
                  'runtime': 'claude-code'}
        client = NS(post=lambda *_: response)
        with mock.patch('qorqut.bootstrap.claude_session.load_registration', return_value=self.registration), \
                mock.patch('qorqut.bootstrap.native_binding.attest', return_value=native), \
                mock.patch('qorqut.bootstrap.claude_session.snapshot_transcript'), \
                mock.patch('qorqut.bootstrap.handoff.request', return_value=None), \
                mock.patch('qorqut.bootstrap.binding.installation_config', return_value={'root': str(self.root)}), \
                mock.patch('qorqut.bootstrap.handoff_worker.load_registration', return_value=self.registration):
            try:
                handle_hook({'hook_event_name': 'UserPromptSubmit', 'session_id': native['session_id']}, self.path,
                            client_factory=lambda _: client)
            except Exception:
                pass
        return self.root / 'state/agent-recovery' / f"reg-{native['session_id']}.json"

    def test_synchronous_response_without_a_binding_leaves_no_pending_file(self):
        pending = self.hook({'ready': True, 'effective_config_id': 'c', 'mandatory_context': {'rendered': 'x'}})
        self.assertFalse(pending.exists())

    def test_the_pending_file_is_there_while_the_response_is_not_yet_known(self):
        native = {'registration_id': 'reg', 'session_id': 's', 'owner': LIVE, 'runtime': 'claude-code'}
        with mock.patch('qorqut.bootstrap.binding.installation_config', return_value={'root': str(self.root)}):
            from qorqut.bootstrap.binding import register_pending, clear_pending
            register_pending(self.path, native)
            pending = self.root / 'state/agent-recovery/reg-s.json'
            self.assertTrue(pending.exists())
            self.assertFalse(clear_pending(self.path, {**native, 'owner': '1:1'}))  # another owner's repair is not ours to clear
            self.assertTrue(pending.exists())
            self.assertTrue(clear_pending(self.path, native))
            self.assertFalse(pending.exists())


if __name__ == '__main__':
    unittest.main()
