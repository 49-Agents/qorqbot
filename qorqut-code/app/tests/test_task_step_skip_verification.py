"""A coordinator's skip must not race an unfinished tool check in the shared engine."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import json
from threading import Barrier, Event
from unittest.mock import patch

from qorqut_agentic import workflows
from qorqut_agentic.errors import StateConflictError, VerificationBlockedError
from qorqut_agentic.runtime import ExecutionResult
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


class EngineSkipDuringVerificationTests(StepModelCase):
    """The same rule on the shared engine, without a host: what is stored is compared row by row."""

    TABLES = ('runs', 'run_arguments', 'run_steps', 'run_attempts', 'run_events', 'workflow_ops', 'invocations')

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.layer.authoring.import_package(
            {'actor_id': 'tests', 'actor_kind': 'host', 'reason': 'skip verification probe'}, 'skip-probe',
            {'files': [
                {'path': 'agentic.yaml', 'content': (
                    "schema_version: 1\nid: skip-probe\nname: Skip probe\ndescription: Probe.\nentries:\n"
                    "  - {id: probe, kind: workflow, description: Check then finish., when_to_use: Never., "
                    "path: workflows/probe.yaml}\n")},
                {'path': 'workflows/probe.yaml', 'content': (
                    f"schema_version: 1\nid: probe\ndescription: Check then finish.\nsteps:\n"
                    f"  - {{id: s1, instructions: Check, check: {{kind: tool, tool: {MODEL_VERIFY}}}}}\n"
                    f"  - {{id: s2, instructions: Finish, depends_on: [s1]}}\n")}]})

    def setUp(self):
        self.run_id = self.start('skip-probe/probe')['run_id']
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
        verifier, original, sent, started = self.verifier(passed), workflows._Run.event, [], Event()
        verifier.release.set()
        pool = ThreadPoolExecutor(max_workers=1)

        def skip():
            started.set()
            return self.skip()

        def record(run, kind, /, **payload):
            original(run, kind, **payload)
            if kind == event:
                sent.append(pool.submit(skip))
                self.assertTrue(started.wait(TIMEOUT))
        try:
            with patch.object(workflows._Run, 'event', record):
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
