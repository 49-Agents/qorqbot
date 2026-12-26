"""A step's tool check that was cut short on a workflow run: the same action takes it up again, and the tool never runs twice
for one unknown outcome."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
import unittest
from unittest.mock import patch

from qorqut_agentic.runtime import ExecutionResult
from test_workflow_run_steps import CHECKED_FLOW, StepCase

TIMEOUT = 20
STOPS = {'before receipt': 'after_workflow_attempt_recorded', 'before tool': 'after_receipt_recorded'}


class ProcessLost(BaseException):
    """The calling process ended here. Not an ``Exception``, so nothing can take it for a verdict."""


def lost(**context):
    raise ProcessLost


class WorkflowRunHintTests(StepCase):
    """A workflow run's agent is not told to repeat a check whose tool may have run, and gets no identifiers."""

    def lose_check(self, run):
        runner, calls = self.operations.steps.runner, []

        class Tool:
            def execute(self, request):
                calls.append(request.invocation_id)
                raise ProcessLost
        runner.runtimes, runner.layer = {'python': Tool()}, None
        with self.assertRaises(ProcessLost):
            self.done(run, 'tool', note='ready')
        runner.layer = None
        return calls

    def test_an_unknown_outcome_is_named_and_the_coordinator_can_skip(self):
        run = self.running(CHECKED_FLOW)
        calls = self.lose_check(run)
        with patch('qorqut_agentic.tools._runner_alive', return_value=False):
            hint = self.done(run, 'tool', note='ready')['hint']
        self.assertIn('may have run', hint)
        self.assertNotIn('done again', hint)
        self.assertNotIn(calls[0], hint)
        answer = self.skip(run, 'tool')
        self.assertIn('may have run', answer['hint'])
        self.assertEqual((answer['next_step']['id'], len(calls)), ('next', 1))

    def test_a_skip_of_a_check_that_never_started_has_no_warning(self):
        run = self.running(CHECKED_FLOW)
        runner = self.operations.steps.runner
        runner.layer = None
        with patch.dict(runner.workflows().ctx.hooks, {STOPS['before receipt']: lost}), self.assertRaises(ProcessLost):
            self.done(run, 'tool', note='ready')
        self.assertNotIn('hint', self.skip(run, 'tool'))

    def closed_by_an_identical_call(self, finished):
        """The first call waits before its tool; an identical one closes the check because the tool's file was changed.
        Answers the run, the tool's runs and what the first call is told, after a new completion when ``finished``."""
        runner, calls, held, go, taken = self.operations.steps.runner, [], Event(), Event(), []

        class Tool:
            def execute(self, request):
                calls.append(request.invocation_id)
                return ExecutionResult('exited', exit_code=0, stdout=b'{"passed": true, "feedback": "seen"}')

        def stop(**context):
            if not taken:
                taken.append(True)
                held.set()
                self.assertTrue(go.wait(TIMEOUT))
        run = self.running(CHECKED_FLOW)
        runner.runtimes, runner.layer = {'python': Tool()}, None
        path, = Path(self.layer.root).rglob('crash.py')
        content, said = path.read_bytes(), {'run_id': run, 'step_id': 'tool', 'note': 'ready'}
        with patch.dict(runner.workflows().ctx.hooks, {STOPS['before receipt']: stop}), ThreadPoolExecutor(max_workers=1) as pool:
            first = pool.submit(self.call, 'workflow_step_done', said, ctx=self.worker_ctx)
            try:
                self.assertTrue(held.wait(TIMEOUT))
                path.write_bytes(content + b'# changed\n')
                self.assertIn('Step tool could not be checked', self.done(run, 'tool', note='ready')['hint'])
                path.write_bytes(content)
                if finished:
                    self.assertEqual(self.done(run, 'tool', note='ready')['next_step']['id'], 'next')
            finally:
                path.write_bytes(content)
                go.set()
            return run, calls, first.result(TIMEOUT)

    def test_a_call_whose_check_an_identical_one_closed_starts_nothing_and_can_be_made_again(self):
        run, calls, answer = self.closed_by_an_identical_call(finished=False)
        self.assertEqual((answer.status, calls), ('ok', []))
        self.assertIn('Step tool could not be checked', answer.data['hint'])
        self.assertEqual(self.done(run, 'tool', note='ready')['next_step']['id'], 'next')
        self.assertEqual(len(calls), 1)

    def test_such_a_call_is_told_when_the_step_was_finished_in_the_meantime(self):
        _, calls, answer = self.closed_by_an_identical_call(finished=True)
        self.assertEqual((answer.status, len(calls)), ('error', 1))
        self.assertIn('Step tool is already completed', answer.error['message'])


if __name__ == '__main__':
    unittest.main()
