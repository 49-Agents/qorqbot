"""A coordinator's skip must not race an unfinished tool check, on a delegated Task and in the shared engine."""
import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from threading import Barrier, Event
from unittest.mock import patch
from uuid import uuid4

from qorqut_agentic.errors import StateConflictError, VerificationBlockedError
from qorqut_agentic.runtime import ExecutionResult
from test_step_runner import VERIFY, RunnerFixture
from test_workflow_step_model import LEAD, WORKER, StepModelCase
from test_workflow_step_model import VERIFY as MODEL_VERIFY

TIMEOUT = 20


class PausedVerifier:
    def __init__(self, passed):
        self.passed = passed
        self.entered = Event()
        self.release = Event()
        self.calls = []

    def execute(self, request):
        self.calls.append(request.invocation_id)
        self.entered.set()
        if not self.release.wait(TIMEOUT):
            raise TimeoutError('The test did not release the verifier')
        verdict = {'passed': self.passed, 'feedback': 'checked'}
        return ExecutionResult('exited', exit_code=0, stdout=json.dumps(verdict).encode())


@contextmanager
def held(verifier, complete):
    """Run ``complete`` in a thread and hold it inside ``verifier``; hands over its future and always releases it."""
    pool = ThreadPoolExecutor(max_workers=1)
    done = pool.submit(complete)
    try:
        if not verifier.entered.wait(TIMEOUT):
            raise AssertionError('The verifier did not start')
        yield done
    finally:
        verifier.release.set()
        pool.shutdown(wait=False, cancel_futures=True)


def together(calls):
    """Make every call in its own thread, all let go by one barrier, and answer their results in order."""
    barrier = Barrier(len(calls))

    def run(call):
        barrier.wait(TIMEOUT)
        return call()
    pool = ThreadPoolExecutor(max_workers=len(calls))
    try:
        return [future.result(timeout=TIMEOUT) for future in [pool.submit(run, call) for call in calls]]
    finally:
        pool.shutdown(wait=False, cancel_futures=True)


class SkipDuringVerificationTests(RunnerFixture):
    def setUp(self):
        super().setUp()
        # A second step keeps the run open even if the first is skipped.
        self.task1 = self.delegated([
            {'text': 'Check', 'check': {'kind': 'tool', 'tool': VERIFY}, 'notify': 'done',
             'hooks': {'done': [{'text': 'Checked.'}], 'skipped': [{'text': 'Bypassed.'}]}},
            'Finish',
        ])
        self.original = self.stored(self.task1)

    def snapshot(self, receipt):
        task = self.stored(self.task1)
        self.assertEqual((task['status'], task['revision']), (self.original['status'], self.original['revision']))
        run = self.plans.run(task)
        first, second = run['steps']
        self.assertEqual((run['state'], second['id'], second['state'], second['attempts']),
                         ('running', 's2', 'pending', []))
        self.assertEqual(self.states(self.read(self.worker, self.task1)['plan_steps']), self.states(run['steps']))
        self.assertEqual(len(first['attempts']), 1)
        attempt = first['attempts'][0]
        self.assertEqual((attempt['actor']['actor_id'], attempt['note']), (self.worker, 'Ready'))
        self.assertEqual(self.verifier.calls, [attempt['invocation_id']])
        with self.layer.workflows.ctx.store.reader() as conn:
            rows = conn.execute('SELECT invocation_id, tool_ref, status, effect_state FROM invocations')
            self.assertEqual([tuple(row) for row in rows], [(attempt['invocation_id'], VERIFY, *receipt)])
        actor = (first['completed_by'] or {}).get('actor_id')
        return {
            'step': (first['state'], first['verification'], {self.worker: 'worker', self.lead: 'lead', None: None}[actor],
                     first['completion_note']),
            'attempt': attempt['status'],
            'ready': [step['id'] for step in run['steps'] if step['ready']],
            'events': [event['type'] for event in run['events'] if event['type'] != 'step_data'],
            'hooks': [item['data']['event'] for item in first['data'] if item['kind'] == 'hook'],
            'notices': [kind for kind, _, _ in self.events(self.task1)],
        }

    def skip(self, reason):
        return self.step(self.lead, 'skip', self.task1, step_id='s1', reason=reason)

    def check_step(self, passed, *, race):
        self.verifier = PausedVerifier(passed)
        self.plans.runner.runtimes = {'python': self.verifier}
        pool = ThreadPoolExecutor(max_workers=1)
        self.addCleanup(pool.shutdown, wait=False, cancel_futures=True)
        done = pool.submit(self.step, self.worker, 'done', self.task1, step_id='s1', note='Ready')
        try:
            self.assertTrue(self.verifier.entered.wait(TIMEOUT), 'The verifier did not start')
            before = self.snapshot(('in_flight', 'possible'))
            self.assertEqual(before, {
                'step': ('active', 'pending', None, None), 'attempt': 'verifying', 'ready': [],
                'events': ['started', 'completion_attempted'], 'hooks': [], 'notices': [],
            })
            if race:
                # Same action, fresh host requests. Both reach the plan while the verifier is held.
                skips = [self.skip('No longer needed') for _ in range(2)]
                held = self.snapshot(('in_flight', 'possible'))
        finally:
            self.verifier.release.set()
            result = done.result(timeout=TIMEOUT)
        answer = self.ok(result)
        final = self.snapshot(('succeeded', 'completed'))
        if race:
            replies = [(reply.status, (reply.error or {}).get('code')) for reply in skips]
            self.assertEqual(replies, [('error', 'validation_error')] * 2,
                             f"During verification {held}, after release {final}, hint {answer.get('hint')!r}")
            self.assertEqual(held, before)
        if passed:
            self.assertEqual(answer['next_step']['id'], 's2')
            self.assertNotIn('hint', answer)
            self.assertEqual(final, {
                'step': ('completed', 'verified', 'worker', 'Ready'), 'attempt': 'verified', 'ready': ['s2'],
                'events': ['started', 'completion_attempted', 'step_completed'],
                'hooks': ['done'], 'notices': ['plan_step_done'],
            })
        else:
            self.assertEqual(answer['next_step']['id'], 's1')
            self.assertIn('s1', answer['hint'])
            self.assertEqual(final, {
                'step': ('active', 'failed', None, None), 'attempt': 'failed', 'ready': ['s1'],
                'events': ['started', 'completion_attempted', 'verification_failed'], 'hooks': [], 'notices': [],
            })
            for _ in range(2):
                self.ok(self.skip('Check waived after failure'))
            self.assertEqual(self.snapshot(('succeeded', 'completed')), {
                'step': ('skipped', 'failed', 'lead', 'Check waived after failure'), 'attempt': 'failed', 'ready': ['s2'],
                'events': ['started', 'completion_attempted', 'verification_failed', 'step_skipped'],
                'hooks': ['skipped'], 'notices': ['plan_step_note'],
            })

    def test_skip_is_refused_before_a_passing_verdict(self):
        self.check_step(True, race=True)

    def test_skip_is_refused_before_a_failing_verdict(self):
        self.check_step(False, race=True)

    def test_coordinator_can_skip_after_a_failed_verdict(self):
        self.check_step(False, race=False)

    # -- the same requests, made again ---------------------------------------------------------------------------------

    def request(self, key):
        """One skip request under a fixed request key, so that it can be repeated as the same request."""
        return self.app.invoke(self.ctx(self.lead), 'tasks_step_skip',
                               {'scope': 'global', 'task_id': self.task1['id'], 'step_id': 's1', 'reason': 'No longer needed'},
                               {'idempotency_key': key, 'expected_revision': self.original['revision']})

    def refuse_together(self, passed):
        """Four concurrent skips while the verifier is held, two of them one request sent twice; answers their keys."""
        self.verifier = PausedVerifier(passed)
        self.plans.runner.runtimes = {'python': self.verifier}
        keys = [str(uuid4()) for _ in range(3)]
        keys.append(keys[0])
        with held(self.verifier, lambda: self.step(self.worker, 'done', self.task1, step_id='s1', note='Ready')) as done:
            before = self.snapshot(('in_flight', 'possible'))
            for reply in together([lambda key=key: self.request(key) for key in keys]):
                self.refused_as(reply, 'validation_error', 'is being verified')
            self.assertEqual(self.snapshot(('in_flight', 'possible')), before)
            self.verifier.release.set()
            self.ok(done.result(timeout=TIMEOUT))
        return keys

    def test_refused_requests_apply_once_under_the_same_keys_after_a_failed_verdict(self):
        keys = self.refuse_together(False)
        self.assertEqual(self.snapshot(('succeeded', 'completed'))['step'], ('active', 'failed', None, None))
        for reply in [*together([lambda key=key: self.request(key) for key in keys]), self.request(keys[0])]:
            self.ok(reply)
        self.assertEqual(self.snapshot(('succeeded', 'completed')), {
            'step': ('skipped', 'failed', 'lead', 'No longer needed'), 'attempt': 'failed', 'ready': ['s2'],
            'events': ['started', 'completion_attempted', 'verification_failed', 'step_skipped'],
            'hooks': ['skipped'], 'notices': ['plan_step_note'],
        })

    def test_refused_requests_stay_refused_under_the_same_keys_after_a_passing_verdict(self):
        keys = self.refuse_together(True)
        verified = self.snapshot(('succeeded', 'completed'))
        self.assertEqual(verified['step'], ('completed', 'verified', 'worker', 'Ready'))
        for reply in together([lambda key=key: self.request(key) for key in keys]):
            self.refused_as(reply, 'validation_error', 'already completed')
        self.assertEqual(self.snapshot(('succeeded', 'completed')), verified)


class EngineSkipDuringVerificationTests(StepModelCase):
    """The same rule on the shared engine, without a host: what is stored is compared row by row."""

    TABLES = ('runs', 'run_arguments', 'run_steps', 'run_attempts', 'run_events', 'workflow_ops', 'invocations')

    def setUp(self):
        self.run_id = self.plan([{'instructions': 'Check', 'check': {'kind': 'tool', 'tool': MODEL_VERIFY}}, 'Finish'])['run_id']
        self.attempt_op, self.skip_op = self.op(), self.op()

    def verifier(self, passed):
        runtime = PausedVerifier(passed)
        replaced = patch.dict(self.workflows.ctx.runtimes, {'python': runtime})
        replaced.start()
        self.addCleanup(replaced.stop)
        return runtime

    def rows(self):
        with self.workflows.ctx.store.reader() as conn:
            return {table: [tuple(row) for row in conn.execute(f'SELECT * FROM {table} ORDER BY rowid')] for table in self.TABLES}

    def current(self):
        return self.workflows.get(self.run_id)['run']

    def finish(self, operation_id=None):
        return self.workflows.complete_step(self.run_id, 's1', WORKER, operation_id or self.attempt_op, 'Ready')['run']

    def skip(self, step_id='s1', operation_id=None):
        return self.workflows.skip_step(self.run_id, step_id, LEAD, operation_id or self.skip_op, 'Not needed')

    def refused(self, words='is being verified', **skip):
        """The skip is refused with ``words`` and leaves every stored row as it was."""
        before = self.rows()
        with self.assertRaises(StateConflictError) as caught:
            self.skip(**skip)
        self.assertIn(words, caught.exception.message)
        self.assertEqual(self.rows(), before)

    def standing(self):
        """What the first step came to: its state, who closed it and why, its attempts, and the run's events."""
        run = self.current()
        step = self.step(run, 's1')
        return ((step['state'], step['verification'], (step['completed_by'] or {}).get('actor_id'), step['completion_note']),
                [attempt['status'] for attempt in step['attempts']], [event['type'] for event in run['events']])

    def receipt(self):
        with self.workflows.ctx.store.reader() as conn:
            row = conn.execute('SELECT i.status, i.effect_state FROM invocations i JOIN run_attempts a '
                               'ON a.invocation_id = i.invocation_id WHERE a.run_id = ?', (self.run_id,)).fetchone()
        return tuple(row)

    def test_concurrent_refusals_store_nothing_and_the_same_operation_applies_once_after_a_failure(self):
        verifier = self.verifier(False)

        def attempt(operation_id):
            try:
                return self.skip(operation_id=operation_id)
            except StateConflictError as error:
                return error.message, error.details
        others = [self.skip_op, self.skip_op, self.op(), self.op()]
        with held(verifier, self.finish) as done:
            before = self.rows()
            replies = together([lambda operation_id=operation_id: attempt(operation_id) for operation_id in others])
            self.assertEqual(replies, [("step 's1' is being verified; it can be skipped once its check has ended",
                                        {'step_id': 's1'})] * 4)
            self.assertEqual(self.rows(), before)
            verifier.release.set()
            done.result(timeout=TIMEOUT)
        events = ['started', 'completion_attempted', 'verification_failed']
        self.assertEqual(self.standing(), (('active', 'failed', None, None), ['failed'], events))
        first, second = together([self.skip, self.skip])
        self.assertEqual(first, second)
        after = self.rows()
        self.assertEqual(self.skip(), first)
        self.assertEqual(self.rows(), after)
        self.assertEqual(self.standing(), (('skipped', 'failed', 'lead-1', 'Not needed'), ['failed'], [*events, 'step_skipped']))
        self.assertEqual(len(verifier.calls), 1)

    def test_a_passing_verdict_stands_and_the_refused_operation_never_applies(self):
        verifier = self.verifier(True)
        with held(verifier, self.finish) as done:
            self.refused()
            verifier.release.set()
            done.result(timeout=TIMEOUT)
        self.refused('already completed')
        self.assertEqual(self.standing(), (('completed', 'verified', 'worker-1', 'Ready'), ['verified'],
                                           ['started', 'completion_attempted', 'step_completed']))
        self.assertEqual(len(verifier.calls), 1)

    def skip_while_recording(self, passed, event):
        """Send the skip while the transaction that records the verdict is open, right after its ``event``; answers the
        skip's refusal, if any. The skip can read the step only once that transaction has committed."""
        verifier, original, sent, started = self.verifier(passed), self.workflows._event, [], Event()
        verifier.release.set()
        pool = ThreadPoolExecutor(max_workers=1)

        def skip():
            started.set()
            return self.skip()

        def record(conn, run_id, kind, actor, payload):
            original(conn, run_id, kind, actor, payload)
            if kind == event:
                sent.append(pool.submit(skip))
                self.assertTrue(started.wait(TIMEOUT))
        try:
            with patch.object(self.workflows, '_event', record):
                self.finish()
                self.assertEqual((len(sent), len(verifier.calls)), (1, 1))
                return sent[0].exception(timeout=TIMEOUT)
        finally:
            pool.shutdown(wait=False, cancel_futures=True)

    def test_a_skip_that_meets_a_failure_being_recorded_follows_it(self):
        self.assertIsNone(self.skip_while_recording(False, 'verification_failed'))
        self.assertEqual(self.standing(), (('skipped', 'failed', 'lead-1', 'Not needed'), ['failed'],
                                           ['started', 'completion_attempted', 'verification_failed', 'step_skipped']))

    def test_a_skip_that_meets_a_pass_being_recorded_is_refused(self):
        self.assertIn('already completed', self.skip_while_recording(True, 'step_completed').message)
        self.assertEqual(self.standing(), (('completed', 'verified', 'worker-1', 'Ready'), ['verified'],
                                           ['started', 'completion_attempted', 'step_completed']))

    def test_a_second_attempt_under_way_refuses_the_skip_again(self):
        first = self.verifier(False)
        first.release.set()
        self.finish()
        second = self.verifier(True)
        with held(second, lambda: self.finish(self.op())) as done:
            self.refused()
            second.release.set()
            done.result(timeout=TIMEOUT)
        self.assertEqual(self.standing()[:2], (('completed', 'verified', 'worker-1', 'Ready'), ['failed', 'verified']))
        self.assertEqual((len(first.calls), len(second.calls)), (1, 1))

    def test_a_later_step_can_still_be_skipped_while_the_first_is_verified(self):
        verifier = self.verifier(True)
        with held(verifier, self.finish) as done:
            run = self.skip('s2')['run']
            self.assertEqual((run['state'], self.step(run, 's2')['state']), ('running', 'skipped'))
            self.refused(operation_id=self.op())
            verifier.release.set()
            self.assertEqual(done.result(timeout=TIMEOUT)['state'], 'completed')
        self.assertEqual(self.standing(), (('completed', 'verified', 'worker-1', 'Ready'), ['verified'],
                                           ['started', 'completion_attempted', 'step_skipped', 'step_completed', 'completed']))
        self.assertEqual(len(verifier.calls), 1)

    def test_an_attempt_blocked_by_a_pause_is_skipped_without_counting_as_verified(self):
        verifier = self.verifier(True)
        with held(verifier, self.finish) as done:
            self.workflows.pause(self.run_id, LEAD, self.op())
            self.refused('run is paused')
            self.workflows.resume(self.run_id, LEAD, self.op())
            # The run goes on, and the verdict is still to come.
            self.refused()
            verifier.release.set()
            with self.assertRaises(VerificationBlockedError):
                done.result(timeout=TIMEOUT)
        events = ['started', 'completion_attempted', 'pause', 'resume', 'verification_blocked']
        self.assertEqual(self.standing(), (('active', 'blocked', None, None), ['blocked'], events))
        attempts = self.rows()['run_attempts']
        self.skip()
        self.assertEqual(self.standing(), (('skipped', 'blocked', 'lead-1', 'Not needed'), ['blocked'],
                                           [*events, 'step_skipped']))
        self.assertEqual(self.rows()['run_attempts'], attempts)
        # The repeated completion reads its stored answer: it neither runs the tool nor moves the skipped step.
        stored = self.rows()
        with self.assertRaises(VerificationBlockedError):
            self.finish()
        self.assertEqual(self.rows(), stored)
        self.assertEqual((self.receipt(), len(verifier.calls)), (('succeeded', 'completed'), 1))

    def test_a_cancelled_run_takes_no_skip_and_no_late_verdict(self):
        verifier = self.verifier(True)
        with held(verifier, self.finish) as done:
            self.assertEqual(self.workflows.cancel(self.run_id, LEAD, self.op())['run']['state'], 'cancelled')
            self.refused('run is cancelled')
            verifier.release.set()
            with self.assertRaises(VerificationBlockedError):
                done.result(timeout=TIMEOUT)
        self.refused('run is cancelled')
        self.assertEqual(self.standing(), (('active', 'blocked', None, None), ['blocked'],
                                           ['started', 'completion_attempted', 'cancel', 'verification_blocked']))
        self.assertEqual(len(verifier.calls), 1)

    def test_an_attempt_interrupted_before_its_tool_ran_is_closed_by_the_skip(self):
        class Interrupted(BaseException):
            pass

        def interrupt(**context):
            raise Interrupted
        verifier = self.verifier(False)
        verifier.release.set()
        with patch.dict(self.workflows.ctx.hooks, {'after_workflow_attempt_recorded': interrupt}), self.assertRaises(Interrupted):
            self.finish()
        # The store is shared by the tests of this class: no receipt may be added to it.
        receipts = self.rows()['invocations']
        self.skip()
        standing = (('skipped', 'blocked', 'lead-1', 'Not needed'), ['blocked'],
                    ['started', 'completion_attempted', 'step_skipped', 'verification_blocked'])
        self.assertEqual(self.standing(), standing)
        with self.assertRaises(VerificationBlockedError) as raised:
            self.finish()
        self.assertEqual(raised.exception.details['reason'], 'step_skipped')
        self.assertEqual((self.standing(), verifier.calls, self.rows()['invocations']), (standing, [], receipts))

    def test_skipping_after_an_unknown_effect_keeps_the_effect_unresolved(self):
        class Died(BaseException):
            """The process ended inside the tool: no result is recorded for the call."""
        verifier = self.verifier(True)

        def die(request):
            verifier.calls.append(request.invocation_id)
            raise Died
        with patch.object(verifier, 'execute', die):
            with self.assertRaises(Died):
                self.finish()
            self.refused()
            self.assertEqual(self.receipt(), ('in_flight', 'possible'))
            with patch('qorqut_agentic.tools._runner_alive', return_value=False), self.assertRaises(VerificationBlockedError):
                self.finish()
            self.assertEqual(self.receipt(), ('indeterminate', 'unknown'))
            self.skip()
        events = ['started', 'completion_attempted', 'verification_blocked', 'step_skipped']
        self.assertEqual(self.standing(), (('skipped', 'blocked', 'lead-1', 'Not needed'), ['blocked'], events))
        self.assertEqual(self.receipt(), ('indeterminate', 'unknown'))
        # What the tool did can still be established afterwards, and that does not reopen or verify the step.
        self.layer.tools.reconcile(verifier.calls[0], 'effect_confirmed', 'Seen in the log', WORKER)
        self.assertEqual(self.receipt(), ('reconciled', 'completed'))
        self.assertEqual(self.standing(), (('skipped', 'blocked', 'lead-1', 'Not needed'), ['blocked'], events))
        self.assertEqual(len(verifier.calls), 1)
