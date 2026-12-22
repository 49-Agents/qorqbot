"""Messages held by Tasks in an agent's compaction handoff."""
from dataclasses import replace

from qorqut_operations.contracts import DomainError, InvocationOptions, PolicyDecision, plain
from qorqut_operations.tasks.types import LINE_LIMIT

from test_compaction_handoff import HandoffCase, NAME, STOPPED


class CompactionOnTasksTests(HandoffCase):
    def test_opening_shows_parts_and_the_next_form_carries_only_partly(self):
        self.say('Pay the creators.\nFix the car too.', 10)
        self.say('Find a dentist.', 20)
        self.filed([
            {'id': 'm1', 'status': 'on_tasks', 'note': 'Both are started.', 'parts': [
                {'task_id': self.pay, 'part': 'Pay the creators', 'next_step': 'Pay Sanzida'},
                {'task_id': self.car, 'part': 'Fix the car'}]},
            {'id': 'm2', 'status': 'partly', 'note': 'Still looking.', 'task_id': self.pay},
        ])
        opening = self.open()
        self.assertIn('[2026-11-18 09:10 UTC, chat] Pay the creators.\nFix the car too.\n'
                      '    ON TASKS: Both are started.\n'
                      f'      - Pay the creators Read: Task "Pay creators" ({self.pay}). Next step: Pay Sanzida\n'
                      f'      - Fix the car Read: Task "Fix the car" ({self.car}).', opening)
        self.assertNotIn('NO STATUS', opening)
        listed = self.form()
        self.assertEqual([(item['id'], item['text']) for item in listed], [('m1', 'Find a dentist.')])
        self.assertEqual(listed[0]['open']['status'], 'partly')
        self.assertEqual(listed[0]['open']['note'], 'Still looking.')
        with self.db.transaction() as uow:
            _, request = self.tool.ask(self.ctx(self.lead), uow)
        self.assertIn('Find a dentist.\n    your last handoff: partly. Still looking.', request)
        self.assertNotIn('Fix the car too.', request)

    def test_two_parts_write_each_task_and_store_the_handoff(self):
        message_id = self.say('Pay the creators and fix the car.', 10)
        self.say('A separate request.', 20)
        result = self.filed([
            {'id': 'm1', 'status': 'on_tasks', 'note': 'Both are started.', 'parts': [
                {'task_id': self.pay, 'part': 'Pay the creators', 'next_step': 'Pay Sanzida'},
                {'task_id': self.car, 'part': 'Fix the car', 'next_step': 'Call the shop'}]},
            {'id': 'm2', 'status': 'done', 'note': 'Finished.'},
        ])
        self.assertEqual(result['tasks'], [{'task_id': self.pay, 'set': 'note and next step'},
                                           {'task_id': self.car, 'set': 'note and next step'}])
        prefix = f"Handoff: this Task holds a part of the owner's message of 2026-11-18 09:10 UTC ({message_id}): "
        self.assertEqual(self.seen(self.pay), ('Pay Sanzida', [prefix + 'Pay the creators. Both are started.']))
        self.assertEqual(self.seen(self.car, self.project), ('Call the shop', [prefix + 'Fix the car. Both are started.']))
        filing = self.rows()[0]['filing_json']
        entry = filing['messages'][0]
        self.assertEqual({key: entry[key] for key in ('status', 'note', 'task', 'next_step', 'parts')}, {
            'status': 'on_tasks', 'note': 'Both are started.', 'task': None, 'next_step': '', 'parts': [
                {'task': {'id': self.pay, 'project_id': None, 'title': 'Pay creators'},
                 'part': 'Pay the creators', 'next_step': 'Pay Sanzida'},
                {'task': {'id': self.car, 'project_id': self.project, 'title': 'Fix the car'},
                 'part': 'Fix the car', 'next_step': 'Call the shop'}]})
        self.assertNotIn('parts', filing['messages'][1])
        self.assertNotIn('Pay the creators and fix the car.', str(filing))
        self.assertNotIn('Pay the creators and fix the car.', self.seen(self.pay)[1][0])

    def test_a_task_shared_between_messages_gets_one_note_and_the_last_step(self):
        first = self.say('Pay Liam.', 10)
        second = self.say('Pay Sanzida.', 20)
        result = self.filed([
            {'id': 'm1', 'status': 'on_tasks', 'note': 'First started.', 'parts': [
                {'task_id': self.pay, 'part': 'Liam', 'next_step': 'Pay Liam'}]},
            {'id': 'm2', 'status': 'on_tasks', 'note': 'Second started.', 'parts': [
                {'task_id': self.pay, 'part': 'Sanzida', 'next_step': 'Pay Sanzida'}]},
        ])
        self.assertEqual(result['tasks'], [{'task_id': self.pay, 'set': 'note and next step'}])
        self.assertEqual(self.seen(self.pay), ('Pay Sanzida', [
            f"Handoff: this Task holds a part of the owner's message of 2026-11-18 09:10 UTC ({first}): Liam. First started.\n"
            f"Handoff: this Task holds a part of the owner's message of 2026-11-18 09:20 UTC ({second}): Sanzida. Second started."]))

    def test_a_worker_can_file_a_part_on_a_task_it_may_write(self):
        message_id = self.say('Pay the creators.', 10)
        entry = {'id': 'm1', 'status': 'on_tasks', 'note': 'Started.', 'parts': [
            {'task_id': self.pay, 'part': 'Pay the creators', 'next_step': 'Pay Sanzida'}]}
        result = plain(self.ok(self.file([entry], who=self.worker)))
        self.assertEqual(result['tasks'], [{'task_id': self.pay, 'set': 'note and next step'}])
        self.assertEqual(self.seen(self.pay), ('Pay Sanzida', [
            f"Handoff: this Task holds a part of the owner's message of 2026-11-18 09:10 UTC ({message_id}): "
            'Pay the creators. Started.']))

    def test_invalid_parts_are_refused_without_writing(self):
        self.say('Pay the creators today.', 10)
        part = {'task_id': self.pay, 'part': 'Pay the creators'}
        cases = [
            ({}, 'm1 is on_tasks and names no parts'),
            ({'parts': []}, 'm1 is on_tasks and names no parts'),
            ({'parts': [part], 'task_id': self.pay}, 'm1 is on_tasks: give parts instead of task_id and next_step'),
            ({'parts': [part], 'next_step': ''}, 'm1 is on_tasks: give parts instead of task_id and next_step'),
            ({'parts': [part, {**part, 'task_id': f' {self.pay} '}]}, f'm1 names Task {self.pay} twice'),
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

