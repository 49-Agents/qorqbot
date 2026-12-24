"""A step's tool check that was cut short: the same action takes it up again, and the tool never runs twice for one
unknown outcome. Covered on a delegated Task, in the shared engine, and with a process that really ends."""
import json
import subprocess
import sys
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import contextmanager
from pathlib import Path
from threading import Barrier, Event, get_ident
from unittest.mock import patch
from uuid import uuid4

from qorqut_agentic.cli import dispatch
from qorqut_agentic.errors import AgenticError, NotFoundError, StateConflictError, VerificationBlockedError
from qorqut_agentic.runtime import ExecutionResult
from test_step_runner import VERIFY, RunnerFixture
from test_workflow_run_steps import CHECKED_FLOW, StepCase

TIMEOUT = 20
IN_FLIGHT, SUCCEEDED, UNKNOWN = ('in_flight', 'possible'), ('succeeded', 'completed'), ('indeterminate', 'unknown')
STOPS = {'before receipt': 'after_workflow_attempt_recorded', 'before tool': 'after_receipt_recorded'}
# Runs one engine completion in its own process and ends that process inside the tool, after the tool's effect.
CHILD = """import json, os, sys
from qorqut_agentic import AgenticLayer
job = json.loads(sys.argv[1])
class Tool:
    def execute(self, request):
        with open(job['effects'], 'a') as effects:
            effects.write(request.invocation_id + '\\n')
        os._exit(41)
layer = AgenticLayer.open(job['root'], job['state'], runtimes={'python': Tool()}, attribution_source='host_authenticated')
layer.workflows.complete_step(*job['arguments'])
"""


class ProcessLost(BaseException):
    """The calling process ended here. Not an ``Exception``, so nothing can take it for a verdict."""


def lost(**context):
    raise ProcessLost


class Verifier:
    """The check tool: counts its runs and the receipts it found saved when it was entered."""

    def __init__(self, case):
        self.case, self.calls, self.found = case, [], []
        self.output, self.loses, self.hold = {'passed': True, 'feedback': 'seen'}, False, False
        self.entered, self.release = Event(), Event()

    def execute(self, request):
        self.calls.append(request.invocation_id)
        self.found.append(self.case.receipts().get(request.invocation_id))
        self.entered.set()
        if self.hold and not self.release.wait(TIMEOUT):
            raise TimeoutError('The test did not release the verifier')
        if self.loses:
            self.loses = False
            raise ProcessLost
        return ExecutionResult('exited', exit_code=0, stdout=json.dumps(self.output).encode())


class RecoveryCase(RunnerFixture):
    plan = [{'text': 'Check', 'check': {'kind': 'tool', 'tool': VERIFY}, 'notify': 'done',
             'hooks': {'done': [{'text': 'Checked.'}], 'skipped': [{'text': 'Bypassed.'}]}}, 'Finish']

    def setUp(self):
        super().setUp()
        self.task1 = self.delegated(self.plan)
        self.verifier = Verifier(self)
        self.reopen({'python': self.verifier})

    def reopen(self, runtimes=None):
        """Open the plan store anew, as a restarted service does."""
        if runtimes is not None:
            self.plans.runner.runtimes = runtimes
        self.plans.runner.layer = None
        self.engine = self.plans.runner.workflows()

    def receipts(self):
        with self.layer.workflows.ctx.store.reader() as conn:
            return {row[0]: (row[1], row[2]) for row in
                    conn.execute('SELECT invocation_id, status, effect_state FROM invocations ORDER BY rowid')}

    def mark(self, note='ready', who=None, key=None, revision=None):
        arguments = {'scope': 'global', 'task_id': self.task1['id'], 'step_id': 's1', 'note': note}
        return self.app.invoke(self.ctx(who or self.worker), 'tasks_step_done', arguments, {
            'expected_revision': revision or self.stored(self.task1)['revision'], 'idempotency_key': key or str(uuid4())})

    def cut(self, where):
        """Lose the process of a worker's action at ``where`` and open the store again."""
        with self.assertRaises(ProcessLost):
            if where in STOPS:
                self.engine.ctx.hooks[STOPS[where]] = lost
                self.mark()
            elif where == 'in tool':
                self.verifier.loses = True
                self.mark()
            else:
                with patch.object(self.engine, '_finish_verification', side_effect=ProcessLost):
                    self.mark()
        self.reopen()
        receipts = {'before receipt': [], 'after tool': [SUCCEEDED]}.get(where, [IN_FLIGHT])
        self.stands(['verifying'], receipts, int(where in ('in tool', 'after tool')), verification='pending')
        self.first = self.engine_step(self.task1, 's1')['attempts'][0]

    def stands(self, attempts, receipts, calls, state='active', verification=None):
        step = self.engine_step(self.task1, 's1')
        self.assertEqual(([item['status'] for item in step['attempts']], list(self.receipts().values()),
                          len(self.verifier.calls), step['state']), (attempts, receipts, calls, state))
        self.assertEqual(self.verifier.found, [IN_FLIGHT] * calls, 'the tool ran without a saved receipt')
        if verification is not None:
            self.assertEqual(step['verification'], verification)
        done = int(state == 'completed')
        # The coordinator is told, unless the step was finished by the coordinator itself.
        told = int(done and step['completed_by']['actor_id'] != self.lead)
        self.assertEqual([item['data']['event'] for item in step['data']].count('done'), done)
        self.assertEqual([kind for kind, _, _ in self.events(self.task1)].count('plan_step_done'), told)
        return step

    @staticmethod
    @contextmanager
    def runner_gone(gone=True):
        with patch('qorqut_agentic.tools._runner_alive', return_value=not gone):
            yield

    def again(self, attempt=None):
        """The engine operation of ``attempt`` (the first one) repeated exactly."""
        item = attempt or self.first
        run = self.run_of(self.task1)['run_id']
        return self.engine.complete_step(run, 's1', item['actor'], item['operation_id'], item['note'], item['output'])

    def blocked(self, reason, call=None):
        with self.assertRaises(VerificationBlockedError) as raised:
            (call or self.again)()
        self.assertEqual(raised.exception.details['reason'], reason)

    def needs_reconciliation(self):
        """No new completion gets through, by whoever and whichever way it is asked."""
        before = self.receipts(), list(self.verifier.calls), self.engine_step(self.task1, 's1')
        for who in (self.worker, self.lead):
            for note in ('ready', 'another note'):
                answer = self.mark(note, who)
                self.refused_as(answer, 'validation_error', 'reconciliation')
                self.assertNotIn(self.first['invocation_id'], json.dumps(answer.to_dict()))
            with self.assertRaisesRegex(StateConflictError, 'reconciliation'):
                self.engine.complete_step(self.run_of(self.task1)['run_id'], 's1', {'actor_id': who, 'actor_kind': 'agent'},
                                          str(uuid4()), 'ready', {'check': 'tool'})
        self.assertEqual((self.receipts(), self.verifier.calls, self.engine_step(self.task1, 's1')), before)


class InterruptedCheckTests(RecoveryCase):
    def test_the_same_action_finishes_a_check_that_was_cut_short_with_one_tool_run(self):
        for where in ('before receipt', 'after tool'):
            with self.subTest(where):
                self.task1 = self.delegated(self.plan, title=where)
                self.verifier.calls.clear(), self.verifier.found.clear()
                with self.layer.workflows.ctx.store.transaction() as conn:
                    conn.execute('DELETE FROM invocations')
                self.cut(where)
                self.ok(self.mark())
                self.stands(['verified'], [SUCCEEDED], 1, 'completed', 'verified')
                self.ok(self.mark())
                self.stands(['verified'], [SUCCEEDED], 1, 'completed', 'verified')

    def test_the_same_request_key_also_finishes_it(self):
        key = str(uuid4())
        self.engine.ctx.hooks[STOPS['before receipt']] = lost
        with self.assertRaises(ProcessLost):
            self.mark(key=key)
        self.reopen()
        answer = self.ok(self.mark(key=key))
        self.assertEqual(self.ok(self.mark(key=key)), answer)
        self.stands(['verified'], [SUCCEEDED], 1, 'completed', 'verified')

    def test_another_note_or_caller_cannot_take_up_an_open_check(self):
        self.cut('before receipt')
        for answer in (self.mark('another note'), self.mark(who=self.lead), self.mark('another note', self.lead)):
            self.refused_as(answer, 'validation_error', "step 's1' is not ready")
        self.stands(['verifying'], [], 0)

    def test_a_check_with_an_unknown_outcome_is_not_run_again(self):
        self.cut('before tool')
        with self.runner_gone():
            self.ok(self.mark())
        self.stands(['blocked'], [UNKNOWN], 0, verification='blocked')
        self.needs_reconciliation()
        self.blocked('indeterminate')

    def test_only_a_new_completion_after_reconciliation_runs_the_tool_again(self):
        for resolution, effect in (('no_effect_confirmed', 'not_started'), ('effect_confirmed', 'completed')):
            with self.subTest(resolution):
                self.task1 = self.delegated(self.plan, title=resolution)
                self.verifier.calls.clear(), self.verifier.found.clear()
                with self.layer.workflows.ctx.store.transaction() as conn:
                    conn.execute('DELETE FROM invocations')
                self.cut('in tool')
                key = str(uuid4())
                with self.runner_gone():
                    answer = self.ok(self.mark(key=key))
                self.needs_reconciliation()
                self.engine.tools.reconcile(self.first['invocation_id'], resolution, 'looked it up', self.first['actor'])
                resolved = ('reconciled', effect)
                self.stands(['blocked'], [resolved], 1, verification='blocked')
                self.blocked('indeterminate')
                self.assertEqual(self.ok(self.mark(key=key)), answer)
                self.stands(['blocked'], [resolved], 1, verification='blocked')
                self.ok(self.mark())
                self.stands(['blocked', 'verified'], [resolved, SUCCEEDED], 2, 'completed', 'verified')

    def test_a_receipt_that_cannot_be_read_counts_as_unresolved(self):
        self.cut('in tool')
        with self.layer.workflows.ctx.store.transaction() as conn:
            conn.execute('UPDATE invocations SET actor = ?', (json.dumps({'actor_id': self.lead, 'actor_kind': 'agent'}),))
        self.ok(self.mark())
        self.stands(['blocked'], [IN_FLIGHT], 1)
        self.needs_reconciliation()

    def test_a_check_that_still_runs_is_left_to_its_caller(self):
        self.verifier.hold = True
        key = str(uuid4())
        with ThreadPoolExecutor(max_workers=1) as pool:
            owner = pool.submit(self.mark)
            try:
                self.assertTrue(self.verifier.entered.wait(TIMEOUT))
                self.refused_as(self.mark(key=key), 'validation_error', "step 's1' is not ready")
                self.stands(['verifying'], [IN_FLIGHT], 1, verification='pending')
            finally:
                self.verifier.release.set()
            self.ok(owner.result(TIMEOUT))
        # The refusal was not kept as the answer to that request.
        self.ok(self.mark(key=key))
        self.stands(['verified'], [SUCCEEDED], 1, 'completed', 'verified')

    def test_two_callers_that_both_found_no_receipt_run_the_tool_once(self):
        self.cut('before receipt')
        both, found, prepare = Barrier(2), [], self.engine.tools._scratch_dir

        def meet(invocation):
            found.append(len(self.receipts()))
            both.wait(TIMEOUT)
            return prepare(invocation)
        self.verifier.hold = True
        with patch.object(self.engine.tools, '_scratch_dir', side_effect=meet), ThreadPoolExecutor(max_workers=2) as pool:
            calls = [pool.submit(self.mark) for _ in range(2)]
            try:
                first, second = wait(calls, TIMEOUT, FIRST_COMPLETED)
                self.assertEqual((len(first), len(second), found), (1, 1, [0, 0]))
                self.refused_as(first.pop().result(), 'validation_error', "step 's1' is not ready")
            finally:
                self.verifier.release.set()
            self.ok(second.pop().result(TIMEOUT))
        self.stands(['verified'], [SUCCEEDED], 1, 'completed', 'verified')

    def unresolved(self, state):
        """Bring the step to a closed attempt whose receipt is in ``state``."""
        self.task1 = self.delegated(self.plan, title=state)
        self.verifier.calls.clear(), self.verifier.found.clear()
        with self.layer.workflows.ctx.store.transaction() as conn:
            conn.execute('DELETE FROM invocations')
        self.cut('in tool')
        owner = self.first['actor']
        if state == 'unavailable':
            # A receipt under another actor, as no supported path writes it.
            owner = {'actor_id': self.lead, 'actor_kind': 'agent'}
            with self.layer.workflows.ctx.store.transaction() as conn:
                conn.execute('UPDATE invocations SET actor = ?', (json.dumps(owner),))
        if state == 'in flight':
            # The service lives on although the call is gone, so the receipt never turns indeterminate by itself.
            self.refused_as(self.mark(), 'validation_error', "step 's1' is not ready")
        else:
            with self.runner_gone():
                self.ok(self.mark())
            self.needs_reconciliation()
        return owner

    def test_every_unresolved_state_ends_by_reconciling_and_completing_again(self):
        for state in ('in flight', 'indeterminate', 'unavailable'):
            with self.subTest(state):
                owner = self.unresolved(state)
                self.engine.tools.reconcile(self.first['invocation_id'], 'no_effect_confirmed', 'looked it up', owner)
                if state == 'in flight':
                    # The same action closes the open attempt; it does not run the tool.
                    self.ok(self.mark())
                resolved = ('reconciled', 'not_started')
                self.stands(['blocked'], [resolved], 1, verification='blocked')
                self.ok(self.mark())
                self.stands(['blocked', 'verified'], [resolved, SUCCEEDED], 2, 'completed', 'verified')

    def test_a_closed_attempt_with_an_unresolved_receipt_can_be_skipped(self):
        for state, receipt in (('indeterminate', UNKNOWN), ('unavailable', IN_FLIGHT)):
            with self.subTest(state):
                self.unresolved(state)
                self.ok(self.step(self.lead, 'skip', self.task1, step_id='s1', reason='Not needed'))
                self.stands(['blocked'], [receipt], 1, 'skipped', 'blocked')
                self.refused_as(self.mark(), 'validation_error', 'already skipped')
                self.stands(['blocked'], [receipt], 1, 'skipped', 'blocked')

    def test_a_definite_failure_can_be_tried_again(self):
        self.reopen({})
        self.ok(self.mark())
        self.stands(['blocked'], [], 0)
        self.reopen({'python': self.verifier})
        self.verifier.output = {'passed': False, 'feedback': 'not yet'}
        self.ok(self.mark())
        self.stands(['blocked', 'failed'], [SUCCEEDED], 1, verification='failed')
        self.verifier.output = {'nothing': 'of use'}
        self.ok(self.mark())
        self.verifier.output = {'passed': True, 'feedback': 'fine'}
        self.ok(self.mark())
        self.stands(['blocked', 'failed', 'blocked', 'verified'], [SUCCEEDED] * 3, 3, 'completed', 'verified')

    def test_a_process_that_ends_between_the_effect_and_its_result_is_not_repeated(self):
        taken, folder = [], Path(self.layer.state).parent

        def take(*arguments):
            taken.append(arguments)
            raise ProcessLost
        with patch.object(self.engine, 'complete_step', side_effect=take), self.assertRaises(ProcessLost):
            self.mark()
        job = {'root': str(self.layer.root), 'state': str(self.layer.state), 'effects': str(folder / 'effects'),
               'arguments': taken[0]}
        child = subprocess.run([sys.executable, '-c', CHILD, json.dumps(job)], capture_output=True, text=True, timeout=90)
        self.assertEqual(child.returncode, 41, child.stderr)
        self.reopen()
        self.first = self.stands(['verifying'], [IN_FLIGHT], 0)['attempts'][0]
        self.assertEqual((folder / 'effects').read_text().split(), [self.first['invocation_id']])
        # No stand-in here: the engine finds for itself that the process is gone.
        self.ok(self.mark())
        self.stands(['blocked'], [UNKNOWN], 0, verification='blocked')
        self.needs_reconciliation()


class SkipOfACutShortCheckTests(RecoveryCase):
    """The coordinator can skip a step whose check was cut short, unless its tool may still be running."""

    def skip(self, who=None, reason='Worker replaced'):
        return self.step(who or self.lead, 'skip', self.task1, step_id='s1', reason=reason)

    def closed(self, receipts, calls, verdict=None, unresolved=False):
        step = self.stands(['blocked'], receipts, calls, 'skipped', 'blocked')
        attempt, = step['attempts']
        self.assertEqual((attempt['block_reason'], attempt['details']['verdict']), ('step_skipped', verdict))
        self.assertEqual((step['completed_by']['actor_id'], step['completion_note']), (self.lead, 'Worker replaced'))
        event, = [item['payload'] for item in self.run_of(self.task1)['events'] if item['type'] == 'step_skipped']
        self.assertEqual(event.get('unresolved', False), unresolved)
        # Neither the same action nor the same engine operation starts anything afterwards.
        self.refused_as(self.mark(), 'validation_error', 'already skipped')
        self.blocked('step_skipped', lambda: self.again(attempt))
        self.assertEqual(self.engine_step(self.task1, 's1'), step)
        self.assertEqual((list(self.receipts().values()), len(self.verifier.calls)), (receipts, calls))

    def refused_while_running(self):
        before = self.receipts(), self.run_of(self.task1)
        self.refused_as(self.skip(), 'validation_error', 'is being verified')
        self.assertEqual((self.receipts(), self.run_of(self.task1)), before)

    def test_without_a_receipt(self):
        self.cut('before receipt')
        self.ok(self.skip())
        self.closed([], 0)

    def test_with_a_saved_result(self):
        self.cut('after tool')
        self.ok(self.skip())
        self.closed([SUCCEEDED], 1, verdict=True)

    def test_after_the_process_is_gone(self):
        self.cut('in tool')
        self.refused_while_running()
        with self.runner_gone():
            self.ok(self.skip())
        self.closed([UNKNOWN], 1, unresolved=True)

    def test_it_stays_refused_when_nobody_can_tell_whether_the_process_is_gone(self):
        self.cut('in tool')
        for token in ('', 'unreadable', 'another-computer:1:1'):
            with self.layer.workflows.ctx.store.transaction() as conn:
                conn.execute('UPDATE invocations SET runner = ?', (token,))
            self.refused_while_running()

    def test_that_state_ends_when_the_receipt_is_reconciled_through_the_local_command_line_operations(self):
        self.cut('in tool')
        with self.layer.workflows.ctx.store.transaction() as conn:
            conn.execute("UPDATE invocations SET runner = 'another-computer:1:1'")
        self.refused_while_running()
        run = dispatch(self.layer, {'operation': 'workflows.get',
                                    'arguments': {'run_id': self.run_of(self.task1)['run_id']}})['run']
        attempt, = run['steps'][0]['attempts']
        dispatch(self.layer, {'operation': 'tools.reconcile', 'arguments': {
            'invocation_id': attempt['invocation_id'], 'resolution': 'no_effect_confirmed', 'note': 'looked it up',
            'actor': attempt['actor']}})
        self.ok(self.skip())
        self.closed([('reconciled', 'not_started')], 1)

    def test_only_who_may_skip_today_and_only_with_a_reason(self):
        self.cut('before receipt')
        self.ok(self.update(self.lead, self.task1, {'worker_ids': [self.other]}))
        before = self.run_of(self.task1)
        for who, reason in ((self.worker, 'Mine'), (self.other, 'Mine now'), (self.lead, ''), (self.lead, '  ')):
            self.assertEqual(self.skip(who, reason).status, 'error')
        self.refused_as(self.mark(who=self.other), 'validation_error', "step 's1' is not ready")
        self.assertEqual(self.run_of(self.task1), before)
        self.ok(self.skip())
        self.assertEqual(self.engine_step(self.task1, 's1')['state'], 'skipped')

    def test_a_skip_that_comes_before_the_receipt_keeps_the_tool_from_starting(self):
        """The skip lands when the caller has already been let through once and is about to save its receipt."""
        prepare, replies = self.engine.tools._scratch_dir, []

        def skip_now(invocation):
            replies.append(self.skip())
            return prepare(invocation)
        with patch.object(self.engine.tools, '_scratch_dir', side_effect=skip_now):
            self.refused_as(self.mark(), 'validation_error', 'already skipped')
        self.ok(*replies)
        self.closed([], 0)

    def test_a_skip_that_comes_while_the_receipt_is_being_saved_waits_and_is_refused(self):
        admit, replies, asked = self.engine._admit, [], Event()

        def skip():
            asked.set()
            return self.skip()

        def held(conn, *arguments):
            admit(conn, *arguments)
            if conn.in_transaction:
                replies.append(pool.submit(skip))
                self.assertTrue(asked.wait(TIMEOUT))
                # Let through, and the receipt is not saved yet: the skip has to wait for this transaction.
                self.assertEqual(wait(replies, 0.5).done, set())
        self.verifier.hold = True
        with ThreadPoolExecutor(max_workers=2) as pool, patch.object(self.engine, '_admit', side_effect=held):
            owner = pool.submit(self.mark)
            try:
                self.assertTrue(self.verifier.entered.wait(TIMEOUT))
                self.assertEqual(len(replies), 1)
                self.refused_as(replies[0].result(TIMEOUT), 'validation_error', 'is being verified')
                self.stands(['verifying'], [IN_FLIGHT], 1, verification='pending')
            finally:
                self.verifier.release.set()
            self.ok(owner.result(TIMEOUT))
        self.stands(['verified'], [SUCCEEDED], 1, 'completed', 'verified')


class SecondCallTests(RecoveryCase):
    """Two identical calls for one check, of which the second fails: the tool runs once, and only for an open check."""
    FAULTS = {'changed tool': 'revision_conflict', 'busy lock': 'lock_timeout', 'pause': 'control_changed'}

    def fresh(self, title, plan=None):
        """A new Task and a new check tool, so one test can go through several cases."""
        self.task1, self.verifier = self.delegated(plan or self.plan, title=title), Verifier(self)
        self.reopen({'python': self.verifier})
        with self.layer.workflows.ctx.store.transaction() as conn:
            conn.execute('DELETE FROM invocations')

    def skip(self):
        return self.step(self.lead, 'skip', self.task1, step_id='s1', reason='Not needed')

    @contextmanager
    def fault(self, name):
        """A real error for the one call that is made inside."""
        store, lead = self.engine.ctx.store, {'actor_id': self.lead, 'actor_kind': 'agent'}
        if name == 'changed tool':
            path, = Path(self.layer.root).rglob('verify.py')
            content = path.read_bytes()
            path.write_bytes(content + b'# changed\n')
            try:
                yield
            finally:
                path.write_bytes(content)
        elif name == 'pause':
            run = self.run_of(self.task1)['run_id']
            self.engine.pause(run, lead, str(uuid4()))
            self.engine.resume(run, lead, str(uuid4()))
            yield
        else:
            lock, refused = store.lock, []

            def busy(*, exclusive, **more):
                # Only the tool's own lock is taken by somebody else; the check can be closed afterwards.
                if exclusive or refused:
                    return lock(exclusive=exclusive, **more)
                refused.append(True)
                held, free = Event(), Event()

                def hold():
                    with lock(exclusive=True):
                        held.set()
                        free.wait(TIMEOUT)

                @contextmanager
                def wait_in_vain():
                    with ThreadPoolExecutor(max_workers=1) as pool:
                        pool.submit(hold)
                        try:
                            self.assertTrue(held.wait(TIMEOUT))
                            with lock(exclusive=False, timeout=0.05):
                                yield
                        finally:
                            free.set()
                return wait_in_vain()
            with patch.object(store, 'lock', side_effect=busy):
                yield
            self.assertEqual(refused, [True])

    @contextmanager
    def first_held(self, at='reserved'):
        """The first call waits at ``at``: its check is reserved, or let through and about to save its receipt, or its tool
        has ended and nothing is recorded yet. Gives what lets it go on and answers its result."""
        held, go, taken = Event(), Event(), []
        engine, tools = self.engine, self.engine.tools

        def once(original=None):
            def stop(*arguments, **context):
                if not taken:
                    taken.append(True)
                    held.set()
                    self.assertTrue(go.wait(TIMEOUT))
                return original and original(*arguments, **context)
            return stop
        place = {'reserved': patch.dict(engine.ctx.hooks, {STOPS['before receipt']: once()}),
                 'let through': patch.object(tools, '_scratch_dir', once(tools._scratch_dir)),
                 'tool ended': patch.object(engine, '_finish_verification', once(engine._finish_verification))}[at]
        with ThreadPoolExecutor(max_workers=1) as pool, place:
            first = pool.submit(self.mark)
            try:
                self.assertTrue(held.wait(TIMEOUT), 'the first call did not get there')

                def finish():
                    go.set()
                    return first.result(TIMEOUT)
                yield finish
            finally:
                go.set()
                self.verifier.release.set()

    def closed_by_the_second(self, fault):
        """The second call fails for ``fault`` before there is a receipt, and closes the check."""
        with self.fault(fault):
            hint = self.ok(self.mark())['hint']
        self.assertIn(f'Step s1 could not be checked, so it is not finished: the check tool could not give a verdict '
                      f'({self.FAULTS[fault]}). Mark the step done again', hint)
        self.stands(['blocked'], [], 0, verification='blocked')

    def test_the_first_call_starts_nothing_once_the_second_has_closed_the_check(self):
        for fault in self.FAULTS:
            for at in ('reserved', 'let through'):
                for after in ('marked again', 'skipped'):
                    with self.subTest(fault=fault, at=at, after=after):
                        self.fresh(f'{fault} {at} {after}')
                        with self.first_held(at) as finish:
                            self.closed_by_the_second(fault)
                            hint = self.ok(finish())['hint']
                        self.assertIn('Step s1 could not be checked', hint)
                        self.assertIn('Mark the step done again', hint)
                        self.stands(['blocked'], [], 0, verification='blocked')
                        if after == 'skipped':
                            self.ok(self.skip())
                            self.stands(['blocked'], [], 0, 'skipped', 'blocked')
                        else:
                            self.ok(self.mark())
                            self.stands(['blocked', 'verified'], [SUCCEEDED], 1, 'completed', 'verified')

    def test_the_first_call_names_the_step_as_it_is_when_it_was_finished_in_the_meantime(self):
        for plan, said in ((self.plan, 'Step s1 is already {}'), (self.plan[:1], 'Every step of this plan is finished')):
            for fault in self.FAULTS:
                for at in ('reserved', 'let through'):
                    for state in ('completed', 'skipped'):
                        with self.subTest(steps=len(plan), fault=fault, at=at, state=state):
                            self.fresh(f'{len(plan)} {fault} {at} {state}', plan)
                            with self.first_held(at) as finish:
                                self.closed_by_the_second(fault)
                                self.ok(self.mark() if state == 'completed' else self.skip())
                                answer = finish()
                            if state == 'completed':
                                self.stands(['blocked', 'verified'], [SUCCEEDED], 1, 'completed', 'verified')
                            else:
                                self.stands(['blocked'], [], 0, 'skipped', 'blocked')
                            self.refused_as(answer, 'validation_error', said.format(state))

    def test_the_first_call_is_told_when_another_one_checks_the_step_now(self):
        for fault in self.FAULTS:
            with self.subTest(fault):
                self.fresh(fault)
                with self.first_held() as finish, ThreadPoolExecutor(max_workers=1) as pool:
                    self.closed_by_the_second(fault)
                    self.verifier.hold = True
                    third = pool.submit(self.mark)
                    try:
                        self.assertTrue(self.verifier.entered.wait(TIMEOUT))
                        self.refused_as(finish(), 'validation_error', 'was marked done again by another call; see where')
                        self.stands(['blocked', 'verifying'], [IN_FLIGHT], 1, verification='pending')
                        self.refused_as(self.skip(), 'validation_error', 'is being verified')
                    finally:
                        self.verifier.release.set()
                    self.ok(third.result(TIMEOUT))
                self.stands(['blocked', 'verified'], [SUCCEEDED], 1, 'completed', 'verified')

    def test_the_first_call_hears_of_a_failed_verdict_only_while_that_is_where_the_step_stands(self):
        for plan in (self.plan, self.plan[:1]):
            for after in ('nothing', 'skipped', 'completed', 'checked again'):
                with self.subTest(steps=len(plan), after=after):
                    self.fresh(f'{len(plan)} failed {after}', plan)
                    self.verifier.output = {'passed': False, 'feedback': 'Not yet.'}
                    ended = {'skipped': 'already skipped', 'completed': 'already completed'}.get(after)
                    if ended and len(plan) == 1:
                        ended = 'Every step of this plan is finished'
                    with self.first_held() as finish, ThreadPoolExecutor(max_workers=1) as pool:
                        words = 'Step s1 is not finished: its check tool did not pass it. Feedback: Not yet.'
                        self.assertIn(words, self.ok(self.mark())['hint'])
                        self.verifier.output = {'passed': True, 'feedback': 'Fine.'}
                        if after == 'skipped':
                            self.ok(self.skip())
                        elif after == 'completed':
                            self.ok(self.mark())
                        elif after == 'checked again':
                            self.verifier.entered.clear()
                            self.verifier.hold = True
                            third = pool.submit(self.mark)
                            self.assertTrue(self.verifier.entered.wait(TIMEOUT))
                        runs = len(self.verifier.calls)
                        answer = finish()
                        self.assertEqual(len(self.verifier.calls), runs, 'the first call started the tool')
                        if after == 'nothing':
                            self.assertIn(words, self.ok(answer)['hint'])
                        else:
                            self.refused_as(answer, 'validation_error', ended or 'was marked done again by another call')
                        if after == 'checked again':
                            self.verifier.release.set()
                            self.ok(third.result(TIMEOUT))
                    if after == 'nothing':
                        self.ok(self.mark())
                    if after == 'skipped':
                        self.stands(['failed'], [SUCCEEDED], 1, 'skipped', 'failed')
                    else:
                        self.stands(['failed', 'verified'], [SUCCEEDED] * 2, 2, 'completed', 'verified')

    def test_the_answer_names_the_right_step_also_when_the_present_state_cannot_be_read(self):
        for plan in (self.plan, self.plan[:1]):
            with self.subTest(steps=len(plan)):
                self.fresh(f'{len(plan)} unreadable', plan)
                with self.first_held() as finish:
                    self.closed_by_the_second('changed tool')
                    self.ok(self.mark())
                    with patch.object(self.engine, 'plan_run', side_effect=AgenticError('busy', code='lock_timeout')) as read:
                        hint = self.ok(finish())['hint']
                    self.assertTrue(read.called)
                self.assertIn('Step s1 could not be checked, so it is not finished', hint)
                self.assertNotIn('s2', hint)
                # What it says to do next is safe: the step was finished, so nothing runs again.
                self.ok(self.mark())
                self.refused_as(self.mark('another note'), 'validation_error',
                                'Every step of this plan is finished' if len(plan) == 1 else 'already completed')
                self.stands(['blocked', 'verified'], [SUCCEEDED], 1, 'completed', 'verified')

    LATE = (*((fault, 'saving') for fault in FAULTS), ('pause', 'looking'))

    @contextmanager
    def second_without_a_receipt(self, fault, at):
        """The second call found no receipt and waits: it has just looked for one, or is about to save its own. Gives what
        lets it go on and answers its result, and checks that it failed for ``fault``."""
        there, go, errors, tools = Event(), Event(), [], self.engine.tools
        receipt, prepare, finish = tools.receipt, tools._scratch_dir, self.engine._finish_verification

        def stop():
            there.set()
            self.assertTrue(go.wait(TIMEOUT))

        def look(*arguments, **more):
            try:
                return receipt(*arguments, **more)
            except NotFoundError:
                stop()
                raise

        def save(invocation):
            stop()
            return prepare(invocation)

        def note(*arguments):
            errors.extend(item['code'] for item in (arguments[5],) if item)
            return finish(*arguments)
        place = patch.object(tools, 'receipt', look) if at == 'looking' else patch.object(tools, '_scratch_dir', save)
        with ThreadPoolExecutor(max_workers=1) as pool, patch.object(self.engine, '_finish_verification', note):
            with place:
                second = pool.submit(self.mark)
                self.assertTrue(there.wait(TIMEOUT), 'the second call did not get there')
            try:
                def finish_second():
                    with self.fault(fault):
                        go.set()
                        answer = second.result(TIMEOUT)
                    self.assertEqual(errors, [self.FAULTS[fault]])
                    return answer
                yield finish_second
            finally:
                go.set()

    def test_a_second_call_that_fails_while_the_tool_runs_leaves_the_check_open(self):
        for fault, at in self.LATE:
            with self.subTest(fault, at=at):
                self.fresh(f'{fault} {at}')
                self.verifier.hold = True
                with self.first_held() as first, self.second_without_a_receipt(fault, at) as second:
                    with ThreadPoolExecutor(max_workers=1) as pool:
                        answer = pool.submit(first)
                        self.assertTrue(self.verifier.entered.wait(TIMEOUT))
                        self.refused_as(second(), 'validation_error', "step 's1' is not ready")
                        for result, words in ((self.skip(), 'is being verified'), (self.mark('another note'), 'is not ready')):
                            self.refused_as(result, 'validation_error', words)
                        self.stands(['verifying'], [IN_FLIGHT], 1, verification='pending')
                        self.verifier.release.set()
                        hint = self.ok(answer.result(TIMEOUT)).get('hint')
                if fault == 'pause':
                    # The verdict does not count after a pause, as without a second call.
                    self.assertIn('Step s1 could not be checked', hint)
                    self.stands(['blocked'], [SUCCEEDED], 1, verification='blocked')
                    self.ok(self.mark())
                    self.stands(['blocked', 'verified'], [SUCCEEDED] * 2, 2, 'completed', 'verified')
                else:
                    self.assertIsNone(hint)
                    self.stands(['verified'], [SUCCEEDED], 1, 'completed', 'verified')

    def test_a_second_call_that_fails_after_the_tool_ended_goes_by_its_receipt(self):
        for fault, at in self.LATE:
            with self.subTest(fault, at=at):
                self.fresh(f'{fault} {at}')
                with self.tool_ended_meanwhile(fault, at) as (first, second):
                    answers = [second(), first()]
                for answer in answers:
                    hint = self.ok(answer).get('hint')
                    self.assertEqual(hint is None, fault != 'pause', hint)
                if fault == 'pause':
                    self.stands(['blocked'], [SUCCEEDED], 1, verification='blocked')
                    self.ok(self.skip())
                else:
                    self.stands(['verified'], [SUCCEEDED], 1, 'completed', 'verified')

    @contextmanager
    def tool_ended_meanwhile(self, fault, at):
        """The second call found no receipt; since then the first one's tool has ended, and nothing is recorded yet."""
        ended, go, owner = Event(), Event(), []
        save = self.engine.tools._finish

        def stop(*arguments):
            if get_ident() in owner:
                ended.set()
                self.assertTrue(go.wait(TIMEOUT))
            return finish(*arguments)

        def ran(*arguments):
            owner.append(get_ident())
            return save(*arguments)
        with self.first_held() as first, self.second_without_a_receipt(fault, at) as second, \
                ThreadPoolExecutor(max_workers=1) as pool:
            finish = self.engine._finish_verification
            with patch.object(self.engine.tools, '_finish', side_effect=ran), \
                    patch.object(self.engine, '_finish_verification', side_effect=stop):
                answer = pool.submit(first)
                try:
                    self.assertTrue(ended.wait(TIMEOUT), 'the tool of the first call did not end')
                    self.stands(['verifying'], [SUCCEEDED], 1, verification='pending')

                    def last():
                        go.set()
                        return answer.result(TIMEOUT)
                    yield last, second
                finally:
                    go.set()

    def test_a_second_call_that_cannot_record_its_error_leaves_the_check_to_the_first(self):
        finish, failed = self.engine._finish_verification, []

        def busy(*arguments):
            if not failed:
                failed.append(True)
                raise AgenticError('could not acquire the authoring lock in time', code='lock_timeout')
            return finish(*arguments)
        with self.first_held() as first:
            with patch.object(self.engine, '_finish_verification', side_effect=busy), self.fault('changed tool'):
                self.refused_as(self.mark(), 'operation_unavailable', 'busy')
            self.stands(['verifying'], [], 0, verification='pending')
            self.ok(first())
        self.stands(['verified'], [SUCCEEDED], 1, 'completed', 'verified')

    def test_the_call_that_started_the_tool_closes_the_check_when_the_result_cannot_be_saved(self):
        """Nobody else would: the process lives, so the receipt stays in flight. The step must not stay stuck."""
        for after in ('skipped', 'reconciled'):
            with self.subTest(after):
                self.fresh(after)
                with patch.object(self.engine.tools, '_finish', side_effect=AgenticError('no', code='store_error')):
                    hint = self.ok(self.mark())['hint']
                self.assertIn('Step s1 is not finished: its check tool may have run', hint)
                self.stands(['blocked'], [IN_FLIGHT], 1, verification='blocked')
                if after == 'skipped':
                    self.assertIn('may have run', self.ok(self.skip())['hint'])
                    continue
                attempt, = self.engine_step(self.task1, 's1')['attempts']
                self.engine.tools.reconcile(attempt['invocation_id'], 'effect_confirmed', 'looked it up', attempt['actor'])
                self.ok(self.mark())
                self.stands(['blocked', 'verified'], [('reconciled', 'completed'), SUCCEEDED], 2, 'completed', 'verified')


class PauseAtTheReceiptTests(RecoveryCase):
    """A pause comes before the receipt, and the tool never starts, or after it, and the verdict does not count."""

    def pause(self):
        self.engine.pause(self.run_of(self.task1)['run_id'], {'actor_id': self.lead, 'actor_kind': 'agent'}, str(uuid4()))

    def blocked_by_the_pause(self, receipts, calls):
        step = self.stands(['blocked'], receipts, calls, verification='blocked')
        self.assertEqual(step['attempts'][0]['block_reason'], 'control_changed')

    def test_a_pause_that_comes_before_the_receipt_keeps_the_tool_from_starting(self):
        prepare, paused = self.engine.tools._scratch_dir, []

        def pause_now(invocation):
            paused.append(self.pause())
            return prepare(invocation)
        with patch.object(self.engine.tools, '_scratch_dir', side_effect=pause_now):
            self.mark()
        self.assertEqual(len(paused), 1)
        self.blocked_by_the_pause([], 0)

    def test_a_pause_that_comes_while_the_receipt_is_being_saved_waits_and_the_verdict_does_not_count(self):
        admit, pauses, asked = self.engine._admit, [], Event()

        def pause():
            asked.set()
            self.pause()

        def held(conn, *arguments):
            admit(conn, *arguments)
            if conn.in_transaction:
                pauses.append(pool.submit(pause))
                self.assertTrue(asked.wait(TIMEOUT))
                self.assertEqual(wait(pauses, 0.5).done, set())
        self.verifier.hold = True
        with ThreadPoolExecutor(max_workers=2) as pool, patch.object(self.engine, '_admit', side_effect=held):
            owner = pool.submit(self.mark)
            try:
                self.assertTrue(self.verifier.entered.wait(TIMEOUT))
                self.assertEqual(len(pauses), 1)
                pauses[0].result(TIMEOUT)
                self.stands(['verifying'], [IN_FLIGHT], 1, verification='pending')
            finally:
                self.verifier.release.set()
            owner.result(TIMEOUT)
        self.blocked_by_the_pause([SUCCEEDED], 1)


class SkippedDuringCheckTests(RecoveryCase):
    """A step an older version let be skipped while its check was open: the skip stands."""

    def skip_open_step(self):
        run = self.run_of(self.task1)['run_id']
        with self.layer.workflows.ctx.store.transaction() as conn:
            conn.execute("UPDATE run_attempts SET status = 'withdrawn' WHERE run_id = ?", (run,))
        self.ok(self.step(self.lead, 'skip', self.task1, step_id='s1', reason='Not needed'))
        with self.layer.workflows.ctx.store.transaction() as conn:
            conn.execute("UPDATE run_attempts SET status = 'verifying' WHERE run_id = ?", (run,))
        self.skipped = self.kept()
        self.assertEqual(self.skipped[0][:2], ('skipped', 'pending'))

    def kept(self):
        """The step as it was skipped, and everything anybody was told."""
        step = self.engine_step(self.task1, 's1')
        return (tuple(step[name] for name in ('state', 'verification', 'completed_by', 'completion_note', 'completed_at')),
                step['data'], self.events(self.task1))

    def late(self, reason, receipts, calls, verdict=None):
        attempt = self.engine_step(self.task1, 's1')['attempts'][0]
        self.assertEqual((attempt['status'], attempt['block_reason'], attempt['details']['verdict']), ('blocked', reason, verdict))
        self.assertEqual((list(self.receipts().values()), len(self.verifier.calls), self.kept()), (receipts, calls, self.skipped))
        return attempt

    def test_a_late_verdict_stays_on_the_attempt(self):
        for passed in (True, False):
            with self.subTest(passed=passed):
                self.task1 = self.delegated(self.plan, title=str(passed))
                self.verifier = Verifier(self)
                self.verifier.output, self.verifier.hold = {'passed': passed, 'feedback': 'late'}, True
                self.reopen({'python': self.verifier})
                with self.layer.workflows.ctx.store.transaction() as conn:
                    conn.execute('DELETE FROM invocations')
                key = str(uuid4())
                with ThreadPoolExecutor(max_workers=1) as pool:
                    owner = pool.submit(self.mark, key=key)
                    try:
                        self.assertTrue(self.verifier.entered.wait(TIMEOUT))
                        self.skip_open_step()
                    finally:
                        self.verifier.release.set()
                    self.refused_as(owner.result(TIMEOUT), 'validation_error', 'already skipped')
                attempt = self.late('step_skipped', [SUCCEEDED], 1, passed)
                self.assertEqual(attempt['feedback'], 'late')
                self.refused_as(self.mark(key=key), 'validation_error', 'already skipped')
                self.blocked('step_skipped', lambda: self.again(attempt))
                self.late('step_skipped', [SUCCEEDED], 1, passed)

    def test_a_retry_without_a_receipt_does_not_start_the_tool(self):
        self.cut('before receipt')
        self.skip_open_step()
        self.refused_as(self.mark(), 'validation_error', 'already skipped')
        self.late('step_skipped', [], 0)
        self.blocked('step_skipped')
        self.refused_as(self.mark(), 'validation_error', 'already skipped')
        self.late('step_skipped', [], 0)

    def test_an_unknown_outcome_stays_unresolved(self):
        self.cut('in tool')
        self.skip_open_step()
        with self.runner_gone():
            self.refused_as(self.mark(), 'validation_error', 'already skipped')
        attempt = self.late('step_skipped', [UNKNOWN], 1)
        self.assertEqual(attempt['details']['verifier_block_reason'], 'indeterminate')
        self.engine.tools.reconcile(attempt['invocation_id'], 'effect_confirmed', 'looked it up', attempt['actor'])
        self.late('step_skipped', [('reconciled', 'completed')], 1)


class SkippedLastStepTests(SkippedDuringCheckTests):
    """The same when the skip ended the run: the reason is then that the run ended."""
    plan = SkippedDuringCheckTests.plan[:1]

    def late(self, reason, *rest):
        return super().late('control_changed', *rest)

    def blocked(self, reason, call=None):
        super().blocked('control_changed', call)

    def refused_as(self, result, code, fragment):
        super().refused_as(result, code, 'Every step of this plan is finished')


class TaskHintTests(RecoveryCase):
    """Who is told how to settle a check whose outcome is unknown, on a delegated Task."""

    def unknown(self, who=None):
        """Lose ``who``'s check inside its tool; the answer to the same action afterwards, and the attempt."""
        self.verifier.loses = True
        with self.assertRaises(ProcessLost):
            self.mark(who=who)
        self.reopen()
        self.key = str(uuid4())
        with self.runner_gone():
            answer = self.ok(self.mark(who=who, key=self.key))
        self.first, = self.engine_step(self.task1, 's1')['attempts']
        self.assertEqual(self.first['actor']['actor_id'], who or self.worker)
        self.stands(['blocked'], [UNKNOWN], 1, verification='blocked')
        return answer

    def settles(self, who):
        """The hint's own directions, followed by the one it was given to, end with a verified step."""
        call, actor = self.first['invocation_id'], self.first['actor']
        self.assertEqual(self.engine.tools.receipt(call, actor=actor)['receipt']['status'], 'indeterminate')
        self.engine.tools.reconcile(call, 'no_effect_confirmed', 'looked it up', actor)
        self.assertNotIn('hint', self.ok(self.mark(who=who)))
        self.stands(['blocked', 'verified'], [('reconciled', 'not_started'), SUCCEEDED], 2, 'completed', 'verified')

    def test_the_agent_whose_check_it_was_is_given_the_receipt_and_the_way_to_settle_it(self):
        for who in (self.worker, self.lead):
            with self.subTest(who):
                self.task1 = self.delegated(self.plan, title=who)
                self.verifier.calls.clear(), self.verifier.found.clear()
                with self.layer.workflows.ctx.store.transaction() as conn:
                    conn.execute('DELETE FROM invocations')
                hint = self.unknown(who)['hint']
                for words in ('may have run', 'not run again', self.first['invocation_id'], 'tools.receipt', 'tools.reconcile',
                              'trusted local recovery procedure', 'coordinator to skip'):
                    self.assertIn(words, hint)
                self.settles(who)

    def test_the_owner_is_pointed_to_the_operator_and_not_to_an_agents_tools(self):
        hint = self.unknown(self.owner)['hint']
        for words in ('may have run', self.first['invocation_id'], 'authorized operator', 'trusted local recovery procedure',
                      'skip the step'):
            self.assertIn(words, hint)
        self.assertNotIn('tools.re', hint)
        self.settles(self.owner)

    def test_nobody_else_is_given_the_receipt_also_not_through_the_saved_answer(self):
        answer, revision = self.unknown(), self.stored(self.task1)['revision']
        self.assertIn(self.first['invocation_id'], answer['hint'])
        self.assertEqual(self.ok(self.mark(key=self.key, revision=revision)), answer)
        self.ok(self.update(self.lead, self.task1, {'worker_ids': [self.other]}))
        # Exactly the request that was answered, so it reaches the saved answer.
        saved = self.mark(key=self.key, revision=revision)
        replies = [saved, self.mark(), self.mark(who=self.other), self.mark(who=self.lead), self.mark(who=self.owner)]
        self.assertEqual([(item.status, item.error['code']) for item in replies],
                         [('error', 'forbidden')] * 2 + [('error', 'validation_error')] * 3)
        for item in replies:
            said = json.dumps(item.to_dict())
            for words in (self.first['invocation_id'], 'tools.re', 'ready'):
                self.assertNotIn(words, said)
        self.stands(['blocked'], [UNKNOWN], 1, verification='blocked')
        for who in (self.other, self.lead):
            caller = self.ctx(who)
            self.assertNotIn(self.first['invocation_id'], self.plans.recovery(caller, self.first))

    def test_a_skip_says_that_the_tool_may_have_run_and_gives_no_receipt(self):
        self.unknown()
        hint = self.ok(self.step(self.lead, 'skip', self.task1, step_id='s1', reason='Not needed'))['hint']
        self.assertIn('may have run', hint)
        self.assertNotIn(self.first['invocation_id'], hint)
        self.stands(['blocked'], [UNKNOWN], 1, 'skipped', 'blocked')

    def test_a_skip_of_the_last_step_says_both_that_it_may_have_run_and_that_the_plan_is_finished(self):
        self.task1 = self.delegated(self.plan[:1], title='One step')
        self.unknown()
        hint = self.ok(self.step(self.lead, 'skip', self.task1, step_id='s1', reason='Not needed'))['hint']
        self.assertLess(hint.index('may have run'), hint.index('Every step is finished'))

    def test_a_check_that_never_started_keeps_the_ordinary_words(self):
        self.reopen({})
        hint = self.ok(self.mark())['hint']
        self.assertIn('could not be checked', hint)
        self.assertNotIn('may have run', hint)
        self.assertNotIn('hint', self.ok(self.step(self.lead, 'skip', self.task1, step_id='s1', reason='Not needed')))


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
