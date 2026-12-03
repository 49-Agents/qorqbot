"""Messages held by Tasks in an agent's compaction handoff."""
from dataclasses import replace

from qorqut_operations.contracts import DomainError, InvocationOptions, PolicyDecision, plain
from qorqut_operations.tasks.types import LINE_LIMIT

from test_compaction_handoff import HandoffCase, NAME, STOPPED


class CompactionOnTasksTests(HandoffCase):
    def test_invalid_parts_are_refused_without_writing(self):
        self.say('Pay the creators today.', 10)
        part = {'task_id': self.pay, 'part': 'Pay the creators'}
        cases = [
            ({}, 'm1 is on_tasks and names no parts'),
            ({'parts': []}, 'm1 is on_tasks and names no parts'),
            ({'parts': [part], 'task_id': self.pay}, 'm1 is on_tasks: give parts instead of task_id and next_step'),
            ({'parts': [part], 'next_step': ''}, 'm1 is on_tasks: give parts instead of task_id and next_step'),
            ({'parts': [part, {**part, 'task_id': self.pay.upper()}]}, f'm1 names Task {self.pay.upper()} twice'),
        ]
        for fields, problem in cases:
            with self.subTest(fields=fields):
                refusal = self.refused(self.file([{'id': 'm1', 'status': 'on_tasks', 'note': 'Started.', **fields}]), problem)
                self.assertTrue(any(problem in line for line in plain(refusal['details'])['problems']))
                self.assertEqual((self.rows(), self.seen(self.pay)), ([], (None, [])))

        for status in ('done', 'partly', 'remaining'):
            with self.subTest(status=status):
                entry = {'id': 'm1', 'status': status, 'note': 'Started.', 'task_id': self.pay, 'parts': [part]}
                problem = f'm1 is {status} but gives parts'
                refusal = self.refused(self.file([entry]), problem)
                self.assertTrue(any(problem in line for line in plain(refusal['details'])['problems']))
                self.assertEqual((self.rows(), self.seen(self.pay)), ([], (None, [])))

    def test_a_missing_part_task_is_a_problem_and_no_task_is_written(self):
        self.say('Pay the creators today.', 10)
        entry = {'id': 'm1', 'status': 'on_tasks', 'note': 'Started.', 'parts': [
            {'task_id': self.pay, 'part': 'Pay Liam'}, {'task_id': 'missing', 'part': 'Pay Sanzida'}]}
        refusal = self.refused(self.file([entry]), 'm1: Task missing: no Task has this id')
        self.assertEqual(plain(refusal['details'])['problems'], ['m1: Task missing: no Task has this id'])
        self.assertEqual((self.rows(), self.seen(self.pay)), ([], (None, [])))

    def test_parts_obey_their_shape_and_bounds(self):
        self.say('Pay the creators today.', 10)
        part = {'task_id': self.pay, 'part': 'Pay the creators'}
        for parts in ([part] * 9, [{'task_id': self.pay}], [{'part': 'Pay'}],
                      [{**part, 'part': ''}], [{**part, 'part': 'x' * 601}],
                      [{**part, 'next_step': 'x' * (LINE_LIMIT + 1)}]):
            with self.subTest(parts=parts):
                entry = {'id': 'm1', 'status': 'on_tasks', 'note': 'Started.', 'parts': parts}
                self.refused(self.file([entry]), 'Operation arguments are invalid')
                self.assertEqual((self.rows(), self.seen(self.pay)), ([], (None, [])))

    def test_closed_and_archived_part_tasks_are_refused(self):
        self.say('Pay the creators today.', 10)
        archived = self.task(self.lead, 'Archived work')['id']
        self.ok(self.invoke(self.lead, 'tasks_complete', {'task_id': self.pay, 'result': 'All paid'}))
        self.ok(self.invoke(self.lead, 'tasks_update', {'task_id': archived, 'changes': {'archived': True}}))
        for identity in (self.pay, archived):
            with self.subTest(task=identity):
                before = self.seen(identity)
                entry = {'id': 'm1', 'status': 'on_tasks', 'note': 'Started.', 'parts': [
                    {'task_id': identity, 'part': 'Pay the creators'}]}
                problem = (f'm1 is on_tasks but Task {identity} is closed: mark the message done if nothing of it is open, '
                           'or name the open Task that holds the rest.')
                refusal = self.refused(self.file([entry]), problem)
                self.assertEqual(plain(refusal['details'])['problems'], [problem])
                self.assertEqual((self.rows(), self.seen(identity)), ([], before))

    def test_an_unwritable_part_task_is_a_problem_and_writes_nothing(self):
        self.say('Pay the creators today.', 10)
        resolve = self.app.policy.resolve
        self.app.policy.resolve = lambda ctx, descriptor, targets, uow: (
            PolicyDecision('deny', 'test') if descriptor.name in ('tasks_update', 'tasks_comment')
            else resolve(ctx, descriptor, targets, uow))
        entry = {'id': 'm1', 'status': 'on_tasks', 'note': 'Started.', 'parts': [
            {'task_id': self.pay, 'part': 'Pay the creators'}]}
        problem = f'm1: Task {self.pay}: you may not write on this Task'
        for who in (self.worker, self.lead):
            with self.subTest(who=who):
                refusal = self.refused(self.file([entry], who=who), problem)
                self.assertTrue(any(problem in line for line in plain(refusal['details'])['problems']))
                self.assertEqual((self.rows(), self.seen(self.pay)), ([], (None, [])))

    def test_a_task_closed_after_preparation_refuses_application_without_filing(self):
        self.say('Pay the creators today.', 10)
        entry = {'id': 'm1', 'status': 'on_tasks', 'note': 'Started.', 'parts': [
            {'task_id': self.pay, 'part': 'Pay the creators', 'next_step': 'Pay Sanzida'}]}
        args = {'scope': 'global', 'messages': [entry], 'stopped': STOPPED, 'workers': ''}
        ctx = self.ctx(self.lead)
        with self.db.read() as uow:
            plan = self.tool.prepare(ctx, args, InvocationOptions(idempotency_key='prepared-handoff'), uow)
            decisions = self.app._decisions(ctx, self.registry.get(NAME), plan.expected_targets, plan.changes,
                                            uow, namespace='global')
            plan = replace(plan, policy_binding=self.app._binding(ctx, decisions))
        self.ok(self.invoke(self.lead, 'tasks_complete', {'task_id': self.pay, 'result': 'All paid'}))
        before = self.seen(self.pay)
        with self.assertRaises(DomainError) as refusal:
            with self.db.transaction() as uow:
                self.app.apply_prepared(ctx, plan, uow)
        self.assertEqual(refusal.exception.code, 'revision_conflict')
        self.assertEqual((self.rows(), self.seen(self.pay)), ([], before))

