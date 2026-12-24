"""The host's step runner, worked through a Task's plan: the step fields, tool checks, context and hooks.

A small instruction package supplies a text and real package tools; they run on the local process runtime the step runner
registers for its own engine calls, so nothing is stood in for."""
import json
from types import SimpleNamespace as NS
import unittest

from qorqut.agents.step_runner import sent_back
from qorqut.agents.task_plans import HOST_ACTOR, plan_items, plan_key
from qorqut_agentic.errors import AgenticError
from qorqut_operations.contracts import DomainError, plain
from qorqut_operations.tasks.types import attributes, normalize_step

from test_task_plans import PlanFixture

NOTE = 'step-tools/note'
VERIFY = 'step-tools/verify'
LOOKUP = 'step-tools/lookup'
LONG = 'step-tools/long'
SAY = 'step-tools/say'
CRASH = 'step-tools/crash'
NOTE_TEXT = "Keep to the owner's tone.\n"
MANIFEST = """schema_version: 1
id: step-tools
name: Step tools
description: Synthetic package for the step runner tests.
entries:
  - {id: note, kind: instruction, description: A text., when_to_use: Never., path: instructions/note.md}
  - {id: long, kind: instruction, description: A long text., when_to_use: Never., path: instructions/long.md}
  - {id: verify, kind: tool, description: Verifies., when_to_use: Never., path: tools/verify.yaml}
  - {id: lookup, kind: tool, description: Answers., when_to_use: Never., path: tools/lookup.yaml}
  - {id: say, kind: tool, description: Answers with a text., when_to_use: Never., path: tools/say.yaml}
  - {id: crash, kind: tool, description: Fails., when_to_use: Never., path: tools/crash.yaml}
"""
TOOL = """schema_version: 1
description: A tool.
runtime: python
code: tools/{name}.py
input_schema: {{type: object}}
output_schema: {{type: object}}
"""
CODE = {
    # Passes when the note the worker marks the step done with says ok.
    'verify': "import json, sys\np = json.load(sys.stdin)\nok = 'ok' in p.get('completion_note', '')\n"
              "print(json.dumps({'passed': ok, 'feedback': 'fine' if ok else 'The note must say ok.'}))\n",
    'lookup': "import json, sys\np = json.load(sys.stdin)\n"
              "print(json.dumps({'answer': 'found', 'step': p['step_id'], 'purpose': p['purpose'], 'event': p.get('event')}))\n",
    'say': "import json, sys\np = json.load(sys.stdin)\nprint(json.dumps({'text': 'Mind the ' + p['event'] + ' tone.'}))\n",
    'crash': "import sys\nsys.exit(3)\n",
}
FILES = {'agentic.yaml': MANIFEST, 'instructions/note.md': NOTE_TEXT, 'instructions/long.md': 'word ' * 2000,
         **{f'tools/{name}.py': code for name, code in CODE.items()},
         **{f'tools/{name}.yaml': TOOL.format(name=name) for name in CODE}}


class RunnerFixture(PlanFixture):
    def setUp(self):
        super().setUp()
        self.layer.authoring.import_package({'actor_id': 'tests', 'actor_kind': 'host', 'reason': 'step runner tests'},
                                            'step-tools', {'files': [{'path': path, 'content': content} for path, content in FILES.items()]})

    def delegated(self, plan, title='Hooked', **extra):
        """A Task handed to the worker with ``plan``; the coordinator created it."""
        return self.planned(title, plan=plan, **extra)

    def run_of(self, task):
        return self.plans.run(self.stored(task))

    def engine_step(self, task, step_id):
        return next(step for step in self.run_of(task)['steps'] if step['id'] == step_id)

    def done(self, who, task, step_id, **extra):
        return self.ok(self.step(who, 'done', task, step_id=step_id, **extra))

    def recorded(self, task, step_id, kind=None):
        """What the engine holds as data of a step: ``(kind, data)`` in order."""
        return [(record['kind'], record['data']) for record in self.engine_step(task, step_id)['data']
                if kind in (None, record['kind'])]

    def notes(self, result):
        return [(item['step_id'], item['event'], item['text']) for item in result.get('notes', ())]

    def events(self, task, kind=None):
        """The plan step events of the Task as ``(type, summary, deliveries)`` (see ``told``)."""
        return [item for item in self.told(task) if kind in (None, item[0])]


class SentBackWordsTests(unittest.TestCase):
    LEAD, ENDING = 'Step s1 of "T" was sent back', 'Fix it.'

    def test_a_feedback_that_just_fits_is_told_whole_and_one_more_character_is_cut_with_where_it_is_in_full(self):
        room = 500 - len(f'{self.LEAD}. Feedback: . {self.ENDING}')
        whole = sent_back(self.LEAD, 'x' * room, 'tasks_get', self.ENDING)
        self.assertEqual((len(whole), 'cut short' in whole), (500, False))
        cut = sent_back(self.LEAD, 'x' * (room + 1), 'tasks_get', self.ENDING)
        self.assertLessEqual(len(cut), 500)
        self.assertTrue(cut.endswith('… Fix it. The feedback is cut short; tasks_get shows it in full.'), cut)
        # However long the feedback, and whichever tool the home names, the notice ends with that tool.
        self.assertTrue(sent_back(self.LEAD, 'y' * 5000, 'workflow_run_get').endswith('workflow_run_get shows it in full.'))

    def test_the_feedback_is_one_line_with_its_full_stop_once_and_no_feedback_leaves_no_label(self):
        self.assertEqual(sent_back(self.LEAD, 'Get  it\nin writing.', 'tasks_get'), f'{self.LEAD}. Feedback: Get it in writing.')
        self.assertEqual(sent_back(self.LEAD, '', 'tasks_get', self.ENDING), f'{self.LEAD}. Fix it.')


class StepFieldTests(RunnerFixture):
    FIELDS = {'notify': 'done', 'check': {'kind': 'tool', 'tool': VERIFY},
              'context': [{'ref': NOTE}, {'from_step': 's1'}, {'tool': LOOKUP}],
              'hooks': {'started': [{'text': 'Begin.'}], 'done': [{'tool': SAY}, {'notify': 'agent'}],
                        'approved': [{'text_ref': NOTE}]}}

    def test_every_step_field_is_stored_normalized_and_the_key_follows_the_plan(self):
        step = {'hooks': {'done': [{'notify': 'starter'}, {'text': ' Done. '}]}, 'context': [{'from_step': ' s1 '}],
                'check': {'tool': f' {VERIFY} ', 'kind': 'tool'}, 'text': ' Write it up ', 'notify': 'both'}
        task = self.delegated(['Gather', step])
        stored = attributes(self.stored(task))['plan']
        self.assertEqual(stored[1], {'text': 'Write it up', 'notify': 'both', 'check': {'kind': 'tool', 'tool': VERIFY},
                                     'context': [{'from_step': 's1'}],
                                     'hooks': {'done': [{'notify': 'starter'}, {'text': 'Done.'}]}})
        self.assertEqual(plan_items(stored)[1]['context'], [{'from_step': 's1'}])
        # The key follows the stored plan: the same fields in another order are the same plan, another field is another one.
        other = self.delegated(['Gather', {**step, 'check': {'kind': 'tool', 'tool': LOOKUP}}], title='Other')
        self.assertNotEqual(plan_key(self.stored(task)), plan_key({**self.stored(other), 'id': task['id'], 'created_at': self.stored(task)['created_at']}))
        # An empty list of sources or set of hooks is no field at all, where the input schema lets it through.
        self.assertEqual(normalize_step({'text': ' Only text ', 'context': [], 'hooks': {}}), 'Only text')

    def test_invalid_step_fields_are_refused_with_the_reason(self):
        cases = (({'check': {'kind': 'tool'}}, 'names its tool'), ({'check': {'kind': 'tool', 'tool': 'no slash'}}, 'package-id/entry-id'),
                 ({'check': {'kind': 'tool', 'tool': VERIFY, 'path': 'x'}}, 'takes only tool'),
                 ({'check': {'kind': 'review', 'tool': VERIFY}}, 'remove tool'),
                 ({'context': [{}]}, 'one of'), ({'context': [{'ref': NOTE, 'tool': LOOKUP}]}, 'one of'),
                 ({'context': [{'ref': 'nope'}]}, 'package-id/entry-id'), ({'context': [{'url': 'x'}]}, 'one of'),
                 ({'context': [{'ref': NOTE}] * 9}, 'list of 1 to 8'), ({'context': 'x'}, 'list of 1 to 8'),
                 ({'context': [{'from_step': 'first'}]}, 'as s1, s2'),
                 ({'context': [{'from_step': 's2'}]}, 'earlier step'), ({'context': [{'from_step': 's3'}]}, 'earlier step'),
                 ({'hooks': {'later': [{'text': 'x'}]}}, 'one of started'), ({'hooks': {'done': []}}, 'list of 1 to 5'),
                 ({'hooks': {'done': [{'text': 'x'}] * 6}}, 'list of 1 to 5'), ({'hooks': {'done': [{'text': 'x' * 4001}]}}, '4000'),
                 ({'hooks': {'done': [{'text': ' '}]}}, '4000'), ({'hooks': {'done': [{'notify': 'owner'}]}}, 'coordinator, agent, starter'),
                 ({'hooks': {'done': [{'text': 'a', 'notify': 'agent'}]}}, 'one of'), ({'hooks': {'done': [{'tool': 'x'}]}}, 'package-id/entry-id'),
                 ({'hooks': ['x']}, 'event: [action'), ({'hooks': 'x'}, 'event: [action'),
                 ({'hooks': {'done': [{'text': 'x' * 3000}], 'skipped': [{'text': 'y' * 1500}]}}, 'at most 4000 characters'))
        task = self.task(self.lead, 'Badly planned')
        for fields, fragment in cases:
            with self.subTest(fields=fields):
                # The Task layer says what is wrong, in words of its own; step 2 carries the field, so ``from_step: s2``
                # names the step itself and ``s3`` a later one.
                with self.assertRaises(DomainError) as raised:
                    normalize_step({'text': 'Two', **fields}, 2)
                self.assertIn(fragment, raised.exception.message)
                # And the hand-over is refused whole, with nothing stored.
                result = self.invoke(self.lead, 'tasks_delegate', {'task_id': task['id'], 'worker_id': self.worker,
                                                                   'plan': ['One', {'text': 'Two', **fields}, 'Three']})
                self.assertEqual((result.status, (result.error or {}).get('code')), ('error', 'validation_error'), result.to_dict())
        self.assertEqual(list(self.read(self.lead, task)['plan']), [])
        # The first step has no earlier step to take context from.
        with self.assertRaises(DomainError):
            normalize_step({'text': 'x', 'context': [{'from_step': 's1'}]}, 1)
        self.assertEqual(normalize_step({'text': 'x', 'context': [{'from_step': 's1'}]}, 2)['context'], [{'from_step': 's1'}])

    def test_a_step_with_every_field_fits_in_four_thousand_characters_and_not_more(self):
        big = {'text': 'x' * 1000, 'hooks': {'done': [{'text': 'y' * 2900}]}}
        self.assertEqual(len(json.dumps(normalize_step(big), separators=(',', ':'))) < 4000, True)
        with self.assertRaises(DomainError):
            normalize_step({**big, 'hooks': {'done': [{'text': 'y' * 3000}]}})

    def test_a_step_is_added_with_context_and_hooks_and_the_same_rules(self):
        task = self.delegated(['One', 'Two'])
        added = self.ok(self.step(self.worker, 'add', task, text='Check the tone', after='s1',
                                  context=[{'ref': NOTE}, {'from_step': 's1'}], hooks={'started': [{'text': 'Be brief.'}]},
                                  check={'kind': 'tool', 'tool': VERIFY}))
        self.assertEqual(added['plan_steps'][1]['check'], 'tool')
        for bad in ({'context': [{'ref': 'bad'}]}, {'hooks': {'done': []}}, {'check': {'kind': 'tool'}}):
            result = self.step(self.worker, 'add', task, text='Bad', **bad)
            self.assertEqual((result.status, result.error['code']), ('error', 'validation_error'), bad)
        # The engine refuses a from_step that is not before the step: step s2 comes after the one added after s1.
        self.refused(self.step(self.worker, 'add', task, text='Later', after='s1', context=[{'from_step': 's2'}]), 'does not depend on')
        # A reference that does not resolve is refused with the engine's message, and nothing is added.
        self.refused(self.step(self.worker, 'add', task, text='Lost', context=[{'ref': 'step-tools/missing'}]), 'step-tools/missing')
        self.assertEqual([step['id'] for step in self.read(self.worker, task)['plan_steps']], ['s1', 's3', 's2'])

class ReferenceTests(RunnerFixture):
    def test_a_reference_that_cannot_be_resolved_refuses_the_write_with_the_engines_message(self):
        task = self.task(self.lead, 'Referring')
        for fields, fragment in (({'context': [{'ref': 'step-tools/missing'}]}, 'step-tools/missing'),
                                 ({'context': [{'ref': LOOKUP}]}, 'not a text entry'),
                                 ({'hooks': {'done': [{'tool': NOTE}]}}, NOTE), ({'check': {'kind': 'tool', 'tool': 'nowhere/verify'}}, 'nowhere/verify')):
            with self.subTest(fields=fields):
                result = self.invoke(self.lead, 'tasks_delegate', {'task_id': task['id'], 'worker_id': self.worker,
                                                                   'plan': [{'text': 'One', **fields}]})
                self.assertEqual((result.status, result.error['code']), ('error', 'validation_error'), result.to_dict())
                self.assertIn('The plan cannot be handed over', result.error['message'])
                self.assertIn(fragment, result.error['message'])
        self.assertEqual(list(self.read(self.lead, task)['plan']), [])
        # What resolves is accepted, and a plan that names nothing needs no lookup at all.
        self.delegate(task, plan=[{'text': 'One', 'check': {'kind': 'tool', 'tool': VERIFY}, 'context': [{'ref': NOTE}]}])

    def test_a_plan_without_references_is_not_looked_up(self):
        calls = []
        engine = self.plans.workflows()
        original = engine.check_plan
        engine.check_plan = lambda *args, **kwargs: calls.append(args) or original(*args, **kwargs)
        self.addCleanup(setattr, engine, 'check_plan', original)
        self.delegated(['One', {'text': 'Two', 'notify': 'both', 'context': [{'from_step': 's1'}],
                                'hooks': {'done': [{'text': 'x'}, {'notify': 'agent'}]}}])
        self.assertEqual(calls, [])
        self.delegated([{'text': 'One', 'context': [{'ref': NOTE}]}], title='Referring')
        self.assertEqual(len(calls), 1)

    def test_references_resolve_under_the_selection_of_the_first_worker_else_the_coordinator(self):
        asked = []

        def selection(profile, project_id=None):
            asked.append((profile, project_id))
            return {'package_ids': ['no-such-package'] if profile == 'worker' else ['step-tools'], 'project_id': None, 'work_type': None}
        profiles = {self.worker: 'worker', self.lead: 'lead'}
        self.plans.runtime.resolver = NS(profile=lambda principal, connection=None: (profiles[principal.id], {}))
        self.plans.runtime.agentic_view = NS(selection=selection)
        task = self.task(self.lead, 'Selected')
        plan = [{'text': 'One', 'context': [{'ref': NOTE}]}]
        # The worker's selection does not reach the package, so the plan is refused.
        result = self.invoke(self.lead, 'tasks_delegate', {'task_id': task['id'], 'worker_id': self.worker, 'plan': plan})
        self.assertEqual(result.error['code'], 'validation_error')
        self.assertEqual(asked, [('worker', None)])
        # Without a worker the coordinator's selection counts.
        asked.clear()
        with self.db.read() as uow:
            found = self.plans.selection({**self.stored(task), 'fields_json': {'$task': {'plan': plan}}, 'worker_ids_json': []}, uow)
        self.assertEqual(found, {'package_ids': ['step-tools'], 'project_id': None, 'work_type': None})
        self.assertEqual(asked, [('lead', None)])

    def test_the_run_is_started_under_the_selection_and_a_later_action_does_not_conflict(self):
        profiles = {self.worker: 'worker', self.lead: 'lead'}
        current = {'package_ids': ['step-tools']}
        self.plans.runtime.resolver = NS(profile=lambda principal, connection=None: (profiles[principal.id], {}))
        self.plans.runtime.agentic_view = NS(selection=lambda profile, project_id=None: {**current, 'project_id': None, 'work_type': None})
        task = self.delegated([{'text': 'One', 'context': [{'ref': NOTE}]}, 'Two'])
        self.done(self.worker, task, 's1')
        self.assertEqual(self.run_of(task)['selection']['package_ids'], ['step-tools'])
        # The worker's selection moves on; the run that exists is the run, and nothing starts a second one.
        current['package_ids'] = ['step-tools', 'other']
        self.done(self.worker, task, 's2')
        self.assertEqual(self.run_of(task)['state'], 'completed')


    def test_a_running_plan_goes_on_when_its_workers_selection_can_no_longer_be_derived(self):
        broken = []

        def profile(principal, connection=None):
            if broken:
                raise DomainError('inactive_agent', 'Agent identity is missing or inactive')
            return 'worker', {}
        self.plans.runtime.resolver = NS(profile=profile)
        self.plans.runtime.agentic_view = NS(selection=lambda profile, project_id=None: {'package_ids': ['step-tools'], 'project_id': None, 'work_type': None})
        task = self.delegated([{'text': 'One', 'context': [{'ref': NOTE}]}, 'Two', 'Three'])
        later = self.delegated([{'text': 'One', 'context': [{'ref': NOTE}]}], title='Not started')
        self.done(self.worker, task, 's1')
        broken.append(True)
        skipped = self.ok(self.step(self.lead, 'skip', task, step_id='s2', reason='Not needed'))
        self.assertEqual(skipped['next_step']['id'], 's3')
        # A plan that has not been started cannot start without the selection its references are resolved under.
        self.assertEqual(self.step(self.lead, 'done', later, step_id='s1').error['code'], 'inactive_agent')


class OldRunTests(RunnerFixture):
    """A plan run that an older host started, with ``notify`` and ``check`` in the steps' metadata, goes on working."""

    def old_run(self, task, plan, meta):
        """Start the engine run the way the host did before step fields: tags as the metadata of each step."""
        items = [{'instructions': text, 'meta': meta[number]} if meta.get(number) else text for number, text in enumerate(plan)]
        key = plan_key(self.stored(task))
        origin = f"task:global:{task['id']}"
        return self.layer.workflows.start_plan(items, HOST_ACTOR, origin, key)['run']

    def test_an_older_run_keeps_its_key_works_and_shows_its_tags(self):
        asked = self.question()
        plan = [{'text': 'Draft', 'notify': 'both'}, {'text': 'Agree the price', 'check': {'kind': 'review'}},
                {'text': 'Get the approval', 'check': {'kind': 'signoff', 'signoff_id': asked['id']}}, 'Finish']
        task = self.delegated(plan)
        started = self.old_run(task, [step['text'] if isinstance(step, dict) else step for step in plan],
                               {number: {key: value for key, value in step.items() if key != 'text'}
                                for number, step in enumerate(plan) if isinstance(step, dict)})
        self.assertEqual(self.run_of(task)['run_id'], started['run_id'])
        self.assertTrue(all(step.get('check') is None and step.get('notify') is None for step in started['steps']))
        # The tags are read from the metadata.
        tags = lambda steps: [(step['id'], step.get('notify'), step.get('check')) for step in steps]
        self.assertEqual(tags(self.read(self.worker, task)['plan_steps']),
                         [('s1', 'both', None), ('s2', None, 'review'), ('s3', None, 'signoff'), ('s4', None, None)])
        done = self.ok(self.step(self.worker, 'done', task, step_id='s1', note='Drafted'))
        self.assertEqual(tags(done['plan_steps']), [('s1', 'both', None), ('s2', None, 'review'), ('s3', None, 'signoff'), ('s4', None, None)])
        # Notify works as before: the coordinator hears of the finished step.
        self.assertEqual([(kind, who) for kind, _, who in self.events(task)], [('plan_step_done', [self.lead])])
        # Review and a Signoff check work from the metadata too.
        handed = self.ok(self.step(self.worker, 'done', task, step_id='s2', note='Priced'))
        self.assertTrue(handed['plan_steps'][1]['awaiting_review'])
        self.assertEqual([kind for kind, _, _ in self.events(task)], ['plan_step_done', 'plan_step_submitted'])
        self.ok(self.step(self.lead, 'confirm', task, step_id='s2', approved=True))
        self.refused(self.step(self.worker, 'done', task, step_id='s3'), 'it is pending')
        self.answer(asked)
        self.ok(self.step(self.worker, 'done', task, step_id='s3'))
        # No second run was ever started under the key.
        self.assertEqual(self.run_of(task)['run_id'], started['run_id'])
        self.assertEqual(self.plans.runner.workflows().list()['total'], 1)

    def test_an_older_run_with_a_check_still_guards_the_plan(self):
        task = self.delegated([{'text': 'Agree the price', 'check': {'kind': 'review'}}, 'Finish'])
        self.old_run(task, ['Agree the price', 'Finish'], {0: {'check': {'kind': 'review'}}})
        self.ok(self.step(self.worker, 'done', task, step_id='s1', note='Priced'))
        self.refused_as(self.invoke(self.worker, 'tasks_delegate', {'task_id': task['id'], 'worker_id': self.worker, 'plan': ['Other']}),
                        'forbidden', 'unfinished step that is finished by a check')

    def test_an_older_run_started_by_the_old_code_is_never_started_again(self):
        task = self.delegated([{'text': 'Draft', 'notify': 'done'}, 'Finish'])
        started = self.old_run(task, ['Draft', 'Finish'], {0: {'notify': 'done'}})
        engine = self.plans.runner.workflows()
        started_with = []
        original = engine.start_plan
        engine.start_plan = lambda *args, **kwargs: started_with.append(args) or original(*args, **kwargs)
        self.addCleanup(setattr, engine, 'start_plan', original)
        self.ok(self.step(self.worker, 'done', task, step_id='s1'))
        # The new code offers its step fields to the engine, which says it is the run it has: no second run exists.
        self.assertEqual(len(started_with), 1)
        self.assertEqual(self.run_of(task)['run_id'], started['run_id'])
        self.assertEqual(self.engine_step(task, 's1')['state'], 'completed')
        self.assertEqual([kind for kind, _, _ in self.events(task)], ['plan_step_done'])


def plain_views(steps):
    return [dict(step) for step in steps]


class ToolCheckTests(RunnerFixture):
    def plan(self, tool=VERIFY):
        return self.delegated(['Gather', {'text': 'Verify it', 'check': {'kind': 'tool', 'tool': tool}}, 'Finish'])

    def attempts(self, task, step_id='s2'):
        return [(attempt['status'], attempt['feedback']) for attempt in self.engine_step(task, step_id)['attempts']]

    def test_a_passing_tool_finishes_the_step(self):
        task = self.plan()
        self.done(self.worker, task, 's1')
        self.assertEqual(self.read(self.worker, task)['plan_steps'][1]['check'], 'tool')
        answer = self.done(self.worker, task, 's2', note='Looks ok')
        self.assertEqual(self.states(answer['plan_steps']), [('s1', 'completed'), ('s2', 'completed'), ('s3', 'pending')])
        self.assertEqual(plain(answer['next_step']), {'id': 's3', 'text': 'Finish'})
        self.assertNotIn('hint', answer)
        step = self.engine_step(task, 's2')
        self.assertEqual((step['verification'], step['completion_note'], step['output']), ('verified', 'Looks ok', {'check': 'tool'}))
        # The same words again change nothing.
        self.done(self.worker, task, 's2', note='Looks ok')
        self.assertEqual(self.attempts(task), [('verified', 'fine')])

    def test_a_failed_verdict_leaves_the_step_open_and_the_hint_carries_the_feedback(self):
        task = self.plan()
        self.done(self.worker, task, 's1')
        answer = self.done(self.worker, task, 's2', note='Not yet')
        # An attempt that did not pass leaves the step started and unfinished.
        self.assertEqual(self.states(answer['plan_steps']), [('s1', 'completed'), ('s2', 'active'), ('s3', 'pending')])
        self.assertEqual(answer['next_step']['id'], 's2')
        self.assertIn('did not pass it', answer['hint'])
        self.assertIn('The note must say ok.', answer['hint'])
        self.assertEqual(self.attempts(task), [('failed', 'The note must say ok.')])
        # Marking it done again is a new attempt, which is checked again; the lead's call goes the same way.
        self.assertIn('The note must say ok.', self.done(self.worker, task, 's2', note='Still no')['hint'])
        self.assertIn('The note must say ok.', self.done(self.lead, task, 's2', note='Lead says no')['hint'])
        self.assertEqual(len(self.attempts(task)), 3)
        passed = self.done(self.worker, task, 's2', note='Now ok')
        self.assertEqual(self.states(passed['plan_steps'])[1], ('s2', 'completed'))
        self.assertEqual([status for status, _ in self.attempts(task)], ['failed', 'failed', 'failed', 'verified'])
        # Nobody was told of a step that was not finished.
        self.assertEqual(self.events(task), [])

    def test_a_tool_that_could_not_give_a_verdict_blocks_plainly_and_the_lead_can_still_skip(self):
        task = self.plan(CRASH)
        self.done(self.worker, task, 's1')
        answer = self.done(self.worker, task, 's2', note='Please')
        self.assertEqual(self.states(answer['plan_steps']), [('s1', 'completed'), ('s2', 'active'), ('s3', 'pending')])
        self.assertIn('could not be checked', answer['hint'])
        self.assertIn('nonzero_exit', answer['hint'])
        self.assertEqual([status for status, _ in self.attempts(task)], ['blocked'])
        # Again is another attempt; the worker cannot skip, the lead can.
        self.assertIn('could not be checked', self.done(self.worker, task, 's2', note='Please again')['hint'])
        self.refused_as(self.step(self.worker, 'skip', task, step_id='s2', reason='Cannot check'), 'forbidden', 'coordinator')
        skipped = self.ok(self.step(self.lead, 'skip', task, step_id='s2', reason='The tool is broken'))
        self.assertEqual(self.states(skipped['plan_steps'])[1], ('s2', 'skipped'))
        self.assertEqual(skipped['next_step']['id'], 's3')

    def test_the_plain_service_layer_still_has_no_tool_runtime(self):
        with self.assertRaises(AgenticError) as refused:
            self.layer.tools.invoke(LOOKUP, {}, 'plain-layer-call', {'actor_id': self.lead, 'actor_kind': 'agent'})
        self.assertEqual(refused.exception.code, 'runtime_unavailable')
        # The runner's own layer is another layer on the same store, and has one.
        self.assertIsNot(self.plans.runner.workflows(), self.layer.workflows)
        self.assertEqual(self.plans.runner.layer.tools.invoke(
            LOOKUP, {'step_id': 's1', 'purpose': 'context'}, 'runner-layer-call', {'actor_id': self.lead, 'actor_kind': 'agent'}
        )['receipt']['output']['answer'], 'found')


class ContextTests(RunnerFixture):
    PLAN = ['Gather',
            {'text': 'Write', 'context': [{'ref': NOTE}, {'from_step': 's1'}, {'tool': LOOKUP}]},
            {'text': 'Publish', 'context': [{'ref': NOTE}]}]

    def test_context_is_shown_for_the_step_in_hand_and_only_then(self):
        task = self.delegated(self.PLAN)
        # Before the run exists nothing is resolved.
        self.assertEqual([sorted(step) for step in self.read(self.worker, task)['plan_steps']],
                         [['current', 'id', 'state', 'text'], ['id', 'state', 'text'], ['id', 'state', 'text']])
        answer = self.done(self.worker, task, 's1', note='Gathered')
        expected = [{'source': 'ref', 'ref': NOTE, 'text': NOTE_TEXT},
                    {'source': 'step', 'step_id': 's1', 'note': 'Gathered', 'output': None},
                    {'source': 'tool', 'tool': LOOKUP, 'state': 'recorded',
                     'value': {'answer': 'found', 'step': 's2', 'purpose': 'context', 'event': None}}]
        self.assertEqual(plain(answer['next_step']), {'id': 's2', 'text': 'Write', 'context': expected})
        entries = {step['id']: step for step in answer['plan_steps']}
        self.assertEqual(plain(entries['s2']['context']), expected)
        self.assertNotIn('context', entries['s1'])
        self.assertNotIn('context', entries['s3'])
        # A later read shows the same for the step in hand, the tool having run once.
        shown = {step['id']: step for step in self.read(self.worker, task)['plan_steps']}
        self.assertEqual(plain(shown['s2']['context']), expected)
        self.assertNotIn('context', shown['s3'])
        self.assertEqual(len(self.recorded(task, 's2', 'context')), 1)
        # The next step takes over, and the finished one shows none.
        answer = self.done(self.worker, task, 's2')
        self.assertEqual(plain(answer['next_step']['context']), [{'source': 'ref', 'ref': NOTE, 'text': NOTE_TEXT}])
        self.assertNotIn('context', {step['id']: step for step in answer['plan_steps']}['s2'])
        self.assertEqual(self.recorded(task, 's3', 'context'), [])

    def test_a_context_tool_runs_once_however_many_calls_follow(self):
        task = self.delegated(['Gather', {'text': 'Write', 'context': [{'tool': LOOKUP}]}, 'Finish'])
        self.done(self.worker, task, 's1')
        engine = self.plans.runner.workflows()
        runs = []
        original = engine.tools.invoke
        engine.tools.invoke = lambda *args, **kwargs: runs.append(args[0]) or original(*args, **kwargs)
        self.addCleanup(setattr, engine.tools, 'invoke', original)
        # Calls that leave the step in hand where it is, and a repeated one, run nothing.
        self.ok(self.step(self.worker, 'add', task, text='Check', after='s3'))
        self.done(self.worker, task, 's1')
        self.read(self.worker, task)
        self.assertEqual(runs, [])
        self.assertEqual(len(self.recorded(task, 's2', 'context')), 1)

    def test_a_context_that_is_too_long_is_cut_and_marked(self):
        task = self.delegated(['Gather', {'text': 'Write', 'context': [{'ref': LONG}, {'from_step': 's1'}]}])
        answer = self.done(self.worker, task, 's1', note='n' * 100)
        item, source = answer['next_step']['context']
        self.assertEqual((len(item['text']), item['cut']), (8000, True))
        self.assertEqual((item['text'], source['note'], 'cut' in source), ('word ' * 1600, 'n' * 100, False))

    def test_a_context_tool_that_fails_shows_its_error_and_the_step_goes_on(self):
        task = self.delegated(['Gather', {'text': 'Write', 'context': [{'tool': CRASH}]}, 'Finish'])
        answer = self.done(self.worker, task, 's1')
        item, = answer['next_step']['context']
        self.assertEqual((item['source'], item['tool'], item['state']), ('tool', CRASH, 'failed'))
        self.assertEqual(item['error']['code'], 'nonzero_exit')
        self.assertEqual(self.states(self.done(self.worker, task, 's2')['plan_steps']), [('s1', 'completed'), ('s2', 'completed'), ('s3', 'pending')])

    def test_a_step_added_as_the_current_one_gets_its_context_when_it_is_added(self):
        task = self.delegated(['One', 'Two'])
        self.done(self.worker, task, 's1', note='First')
        added = self.ok(self.step(self.worker, 'add', task, text='Now', after='s1', context=[{'tool': LOOKUP}, {'from_step': 's1'}]))
        self.assertEqual(added['next_step']['id'], 's3')
        tool, source = plain(added['next_step']['context'])
        self.assertEqual((tool['state'], tool['value']['step'], source['note']), ('recorded', 's3', 'First'))

    def test_a_step_added_further_on_gets_its_context_when_it_becomes_the_step_in_hand(self):
        task = self.delegated(['One', 'Two'])
        added = self.ok(self.step(self.worker, 'add', task, text='Last', after='s2', context=[{'tool': LOOKUP}, {'from_step': 's2'}]))
        self.assertNotIn('context', {step['id']: step for step in added['plan_steps']}['s3'])
        self.assertEqual(self.recorded(task, 's3', 'context'), [])
        self.done(self.worker, task, 's1')
        answer = self.done(self.worker, task, 's2', note='Second')
        self.assertEqual([item['source'] for item in answer['next_step']['context']], ['tool', 'step'])
        self.assertEqual(answer['next_step']['context'][1]['note'], 'Second')


class HookTests(RunnerFixture):
    HOOKED = ['Gather',
              {'text': 'Write', 'check': {'kind': 'review'}, 'hooks': {
                  'started': [{'text': 'Begin with the headline.'}, {'notify': 'coordinator'}],
                  'submitted': [{'text': 'Handed in.'}],
                  'returned': [{'text': 'Try again, shorter.'}],
                  'approved': [{'tool': SAY}],
                  'done': [{'text': 'All done.'}, {'text_ref': NOTE}, {'tool': SAY}, {'notify': 'agent'}]}},
              'Finish']

    def hook_records(self, task, step_id):
        return [(data['event'], data['action'], data.get('text') or (data.get('value') or {}).get('text') or data.get('error', {}).get('code'))
                for kind, data in self.recorded(task, step_id, 'hook')]

    def inbox(self, who, task):
        """What the agent was told about the Task's plan, oldest first, as ``(type, summary)``."""
        return [(row[0], row[1]) for row in self.rows(
            "SELECT e.event_type, e.summary FROM inbox_events e JOIN inbox_deliveries d ON d.event_id=e.id WHERE d.agent_id=? "
            "AND e.source_type='tasks' AND e.source_id=? AND e.event_type LIKE 'plan_step%' ORDER BY e.id", who, task['id'])]

    def test_every_hook_event_fires_once_in_order_with_every_kind_of_action(self):
        task = self.delegated(self.HOOKED)
        # The step that becomes the step in hand fires its started hooks: the text reaches the worker in the answer.
        answer = self.done(self.worker, task, 's1')
        self.assertEqual(self.notes(answer), [('s2', 'started', 'Begin with the headline.')])
        self.assertEqual(answer['next_step']['notes'], ('Begin with the headline.',))
        self.assertEqual({step['id']: step.get('notes') for step in answer['plan_steps']}['s2'], ('Begin with the headline.',))
        self.assertEqual(self.hook_records(task, 's2'), [('started', 0, 'Begin with the headline.')])
        self.assertEqual(self.inbox(self.lead, task), [('plan_step_started', 'Step s2 of "Hooked" is now in hand: Write.')])
        # Handing the step in fires submitted; the step waits, so it shows no notes and no next step.
        answer = self.done(self.worker, task, 's2', note='Written')
        self.assertEqual(self.notes(answer), [('s2', 'submitted', 'Handed in.')])
        self.assertIsNone(answer['next_step'])
        self.assertNotIn('notes', {step['id']: step for step in answer['plan_steps']}['s2'])
        # The lead sends it back: returned fires, and its text reaches the worker by its inbox, not in the lead's answer.
        returned = self.ok(self.step(self.lead, 'confirm', task, step_id='s2', approved=False, feedback='Too long'))
        self.assertNotIn('notes', returned)
        self.assertEqual([kind for kind, _ in self.inbox(self.worker, task)], ['plan_step_returned', 'plan_step_note'])
        self.assertEqual(self.inbox(self.worker, task)[1], ('plan_step_note', 'Try again, shorter.'))
        # The step in hand again shows what its started and returned hooks handed over, oldest first.
        shown = {step['id']: step for step in self.read(self.worker, task)['plan_steps']}['s2']
        self.assertEqual((shown['feedback'], shown['notes']), ('Too long', ('Begin with the headline.', 'Try again, shorter.')))
        # Handed in again, it is a new submission: the submitted hook fires again.
        self.assertEqual(self.notes(self.done(self.worker, task, 's2', note='Shorter')), [('s2', 'submitted', 'Handed in.')])
        # Approving fires approved and then done, each action in declared order.
        approved = self.ok(self.step(self.lead, 'confirm', task, step_id='s2', approved=True))
        self.assertNotIn('notes', approved)
        self.assertEqual(self.hook_records(task, 's2'), [
            ('started', 0, 'Begin with the headline.'), ('submitted', 0, 'Handed in.'), ('returned', 0, 'Try again, shorter.'),
            ('submitted', 0, 'Handed in.'), ('approved', 0, 'Mind the approved tone.'), ('done', 0, 'All done.'),
            ('done', 1, NOTE_TEXT), ('done', 2, 'Mind the done tone.')])
        self.assertEqual(self.inbox(self.worker, task)[2:], [
            ('plan_step_approved', 'Step s2 of "Hooked" was confirmed: Write. Go on with the plan.'),
            ('plan_step_note', 'Mind the approved tone.'), ('plan_step_note', 'All done.'),
            ('plan_step_note', "Keep to the owner's tone."), ('plan_step_note', 'Mind the done tone.'),
            ('plan_step_done', 'Step s2 of "Hooked" is done: Write. Note: Shorter.')])
        # The finished step shows no notes any more, and the next step is the step in hand.
        later = self.read(self.worker, task)
        self.assertNotIn('notes', {step['id']: step for step in later['plan_steps']}['s2'])

    def test_a_notify_hook_of_a_step_sent_back_words_its_notice_like_the_standing_one(self):
        task = self.delegated(['Gather', {'text': 'Write', 'check': {'kind': 'review'}, 'hooks': {'returned': [{'notify': 'agent'}]}}],
                              title='Notified')
        self.done(self.worker, task, 's1')
        self.done(self.worker, task, 's2', note='Written')
        self.ok(self.step(self.lead, 'confirm', task, step_id='s2', approved=False, feedback='Too long'))
        self.assertEqual(self.inbox(self.worker, task), [
            ('plan_step_returned', 'Step s2 of "Notified" was sent back. Feedback: Too long. Fix it and mark the step done again.'),
            ('plan_step_returned', 'Step s2 of "Notified" was sent back. Feedback: Too long.')])
        # A feedback too long for the summary is cut there too, and the notice ends with where it is in full.
        self.done(self.worker, task, 's2', note='Shorter')
        feedback = ' '.join(f'Point {number} of the feedback.' for number in range(1, 31))
        self.ok(self.step(self.lead, 'confirm', task, step_id='s2', approved=False, feedback=feedback))
        summary = self.inbox(self.worker, task)[-1][1]
        self.assertTrue(summary.startswith('Step s2 of "Notified" was sent back. Feedback: Point 1 of the feedback.'), summary)
        self.assertTrue(summary.endswith('… The feedback is cut short; tasks_get shows it in full.'), summary)
        self.assertLessEqual(len(summary), 500)

    def test_the_tool_of_a_hook_is_run_with_its_event(self):
        task = self.delegated([{'text': 'Only', 'hooks': {'done': [{'tool': LOOKUP}]}}])
        answer = self.done(self.worker, task, 's1')
        record, = [data for kind, data in self.recorded(task, 's1', 'hook')]
        self.assertEqual((record['event'], record['action'], record['tool']), ('done', 0, LOOKUP))
        self.assertEqual(record['value'], {'answer': 'found', 'step': 's1', 'purpose': 'hook', 'event': 'done'})
        # An answer without a text of its own hands nothing over.
        self.assertNotIn('notes', answer)

    def test_a_text_hook_reaches_the_worker_in_the_answer_when_he_calls_and_by_his_inbox_when_the_lead_calls(self):
        plan = [{'text': 'One', 'hooks': {'done': [{'text': 'Thanks.'}]}}, 'Two']
        mine = self.delegated(plan, title='Worker calls')
        self.assertEqual(self.notes(self.done(self.worker, mine, 's1')), [('s1', 'done', 'Thanks.')])
        self.assertEqual(self.inbox(self.worker, mine), [])
        theirs = self.delegated(plan, title='Lead calls')
        answer = self.done(self.lead, theirs, 's1')
        self.assertNotIn('notes', answer)
        self.assertEqual(self.inbox(self.worker, theirs), [('plan_step_note', 'Thanks.')])
        # The inbox keeps the text to the length of an event summary.
        long = self.delegated([{'text': 'One', 'hooks': {'done': [{'text': 'word ' * 300}]}}], title='Long text')
        self.done(self.lead, long, 's1')
        (_, summary), = self.inbox(self.worker, long)
        self.assertEqual((len(summary), summary.endswith('…')), (500, True))

    def test_a_failing_tool_hook_is_recorded_and_blocks_nothing(self):
        task = self.delegated([{'text': 'One', 'hooks': {'done': [{'tool': CRASH}, {'text': 'After the crash.'}, {'notify': 'coordinator'}]}},
                               'Two'])
        answer = self.done(self.worker, task, 's1')
        self.assertEqual(self.states(answer['plan_steps']), [('s1', 'completed'), ('s2', 'pending')])
        self.assertEqual(self.notes(answer), [('s1', 'done', 'After the crash.')])
        self.assertEqual(self.hook_records(task, 's1'), [('done', 0, 'nonzero_exit'), ('done', 1, 'After the crash.')])
        error = self.recorded(task, 's1', 'hook')[0][1]
        self.assertEqual((error['tool'], error['error']['code']), (CRASH, 'nonzero_exit'))
        self.assertEqual([kind for kind, _ in self.inbox(self.lead, task)], ['plan_step_done'])

    def test_a_hook_that_cannot_run_at_all_is_recorded_too(self):
        task = self.delegated([{'text': 'One', 'hooks': {'done': [{'tool': LOOKUP}, {'text': 'Still here.'}]}}, 'Two'])
        engine = self.plans.runner.workflows()
        original = engine.run_step_tool

        def refusing(*args, **kwargs):
            raise AgenticError('the store is busy', code='lock_timeout')
        engine.run_step_tool = refusing
        self.addCleanup(setattr, engine, 'run_step_tool', original)
        answer = self.done(self.worker, task, 's1')
        self.assertEqual(self.notes(answer), [('s1', 'done', 'Still here.')])
        self.assertEqual(self.hook_records(task, 's1'), [('done', 0, 'lock_timeout'), ('done', 1, 'Still here.')])

    def test_a_repeated_call_tells_and_runs_nothing_twice(self):
        task = self.delegated([{'text': 'One', 'hooks': {'done': [{'tool': SAY}, {'text': 'Done.'}, {'notify': 'coordinator'}]}},
                               {'text': 'Two', 'context': [{'tool': LOOKUP}],
                                'hooks': {'started': [{'text': 'Begin.'}, {'notify': 'coordinator'}]}}])
        engine = self.plans.runner.workflows()
        runs = []
        original = engine.tools.invoke
        engine.tools.invoke = lambda *args, **kwargs: runs.append(args[0]) or original(*args, **kwargs)
        self.addCleanup(setattr, engine.tools, 'invoke', original)
        first = self.done(self.worker, task, 's1', note='Done')
        state = (len(runs), self.recorded(task, 's1'), self.recorded(task, 's2'), self.inbox(self.lead, task))
        self.assertEqual(sorted(runs), [LOOKUP, SAY])
        again = self.done(self.worker, task, 's1', note='Done')
        self.assertEqual((len(runs), self.recorded(task, 's1'), self.recorded(task, 's2'), self.inbox(self.lead, task)), state)
        # The repeated call is answered the same, texts included.
        self.assertEqual(plain(again['notes']), plain(first['notes']))
        self.assertEqual(self.notes(first), [('s1', 'done', 'Mind the done tone.'), ('s1', 'done', 'Done.'), ('s2', 'started', 'Begin.')])
        self.assertEqual(len(self.inbox(self.lead, task)), 2)

    def test_an_action_whose_write_failed_runs_its_hooks_and_tells_once_when_it_is_repeated(self):
        task = self.delegated([{'text': 'One', 'hooks': {'done': [{'tool': SAY}, {'text': 'Done.'}, {'notify': 'coordinator'}]}}, 'Two'])
        self.interrupt('tasks_step_done', lambda: self.ok(self.update(self.lead, task, {'next_step': 'Look at it'})))
        self.assertEqual(self.step(self.worker, 'done', task, step_id='s1').status, 'error')
        # The engine and the hooks went ahead of the failed write, which told nobody.
        self.assertEqual(self.engine_step(task, 's1')['state'], 'completed')
        self.assertEqual(len(self.recorded(task, 's1', 'hook')), 2)
        self.assertEqual(self.inbox(self.lead, task), [])
        answer = self.done(self.worker, task, 's1')
        self.assertEqual(self.notes(answer), [('s1', 'done', 'Mind the done tone.'), ('s1', 'done', 'Done.')])
        self.assertEqual(len(self.recorded(task, 's1', 'hook')), 2)
        self.assertEqual([kind for kind, _ in self.inbox(self.lead, task)], ['plan_step_done'])
        self.done(self.worker, task, 's1')
        self.assertEqual([kind for kind, _ in self.inbox(self.lead, task)], ['plan_step_done'])

    def test_the_first_steps_started_hooks_fire_when_the_run_starts_even_after_a_refused_first_call(self):
        task = self.delegated([{'text': 'One', 'hooks': {'started': [{'text': 'Go.'}, {'notify': 'coordinator'}]}}, 'Two'])
        # The first call is refused: the run exists, and nobody is told yet.
        self.refused(self.step(self.worker, 'done', task, step_id='s2'), 'comes after step s1')
        self.assertEqual(self.hook_records(task, 's1'), [('started', 0, 'Go.')])
        self.assertEqual(self.inbox(self.lead, task), [])
        answer = self.done(self.worker, task, 's1')
        self.assertEqual(self.notes(answer), [('s1', 'started', 'Go.')])
        self.assertEqual([kind for kind, _ in self.inbox(self.lead, task)], ['plan_step_started'])
        self.assertEqual(len(self.recorded(task, 's1', 'hook')), 1)
        self.done(self.worker, task, 's2')
        self.assertEqual([kind for kind, _ in self.inbox(self.lead, task)], ['plan_step_started'])

    def test_the_first_calls_failed_write_still_tells_the_first_steps_started_notice_once_when_it_is_repeated(self):
        task = self.delegated([{'text': 'One', 'hooks': {'started': [{'text': 'Go.'}, {'notify': 'coordinator'}]}}, 'Two'])
        self.interrupt('tasks_step_done', lambda: self.ok(self.update(self.lead, task, {'next_step': 'Look at it'})))
        self.assertEqual(self.step(self.worker, 'done', task, step_id='s1').status, 'error')
        self.assertEqual(self.inbox(self.lead, task), [])
        answer = self.done(self.worker, task, 's1')
        self.assertEqual(self.notes(answer), [('s1', 'started', 'Go.')])
        self.assertEqual([kind for kind, _ in self.inbox(self.lead, task)], ['plan_step_started'])
        self.done(self.worker, task, 's1')
        self.assertEqual([kind for kind, _ in self.inbox(self.lead, task)], ['plan_step_started'])
        self.assertEqual(len(self.recorded(task, 's1', 'hook')), 1)

    def test_a_skipped_step_fires_its_skipped_hooks_and_the_next_step_starts(self):
        task = self.delegated([{'text': 'One', 'hooks': {'skipped': [{'text': 'Left out.'}, {'notify': 'agent'}]}},
                               {'text': 'Two', 'hooks': {'started': [{'text': 'Over to you.'}]}}])
        skipped = self.ok(self.step(self.lead, 'skip', task, step_id='s1', reason='Not needed'))
        self.assertNotIn('notes', skipped)
        self.assertEqual(self.hook_records(task, 's1'), [('skipped', 0, 'Left out.')])
        # In the order the hooks ran: the skipped step's two actions, then the next step's started hook.
        self.assertEqual(self.inbox(self.worker, task), [('plan_step_note', 'Left out.'),
                                                       ('plan_step_skipped', 'Step s1 of "Hooked" was skipped: One. Reason: Not needed.'),
                                                       ('plan_step_note', 'Over to you.')])
        self.assertEqual(skipped['next_step']['notes'], ('Over to you.',))

    def test_a_notify_action_goes_to_the_coordinator_the_agents_or_the_starter_and_never_to_the_actor(self):
        hooks = {'done': [{'notify': 'coordinator'}, {'notify': 'agent'}, {'notify': 'starter'}]}
        plan = [{'text': 'One', 'hooks': hooks}, 'Two']
        # The Task was created by the coordinator: it is told once, as the coordinator and as the starter.
        mine = self.delegated(plan, title='By the lead')
        self.done(self.worker, mine, 's1')
        self.assertEqual([kind for kind, _ in self.inbox(self.lead, mine)], ['plan_step_done', 'plan_step_done'])
        self.assertEqual(self.inbox(self.worker, mine), [])
        # The lead acts: nobody else is the acting principal, and the worker is told as the agent side.
        again = self.delegated(plan, title='Lead acts')
        self.done(self.lead, again, 's1')
        self.assertEqual(self.inbox(self.lead, again), [])
        self.assertEqual([kind for kind, _ in self.inbox(self.worker, again)], ['plan_step_done'])
        # Another agent created it: it is the starter.
        task = self.task(self.other, 'By another')
        self.delegate(task, plan=plan)
        self.done(self.worker, task, 's1')
        self.assertEqual([kind for kind, _ in self.inbox(self.other, task)], ['plan_step_done'])
        self.assertEqual([kind for kind, _ in self.inbox(self.lead, task)], ['plan_step_done'])
        # The owner created it: the starter is the coordinator.
        owned = self.task(self.owner, 'By the owner')
        self.delegate(owned, plan=plan)
        self.done(self.worker, owned, 's1')
        self.assertEqual([kind for kind, _ in self.inbox(self.lead, owned)], ['plan_step_done', 'plan_step_done'])
        # A worker who created the Task is not the starter either: the coordinator is.
        own = self.task(self.worker, 'By the worker')
        self.delegate(own, plan=plan)
        self.done(self.lead, own, 's1')
        self.assertEqual([kind for kind, _ in self.inbox(self.worker, own)], ['plan_step_done'])
        self.assertEqual(self.inbox(self.lead, own), [])

    def test_the_notify_tag_of_a_step_keeps_its_meaning_beside_hooks(self):
        task = self.delegated(['One', {'text': 'Two', 'notify': 'both', 'hooks': {'started': [{'notify': 'coordinator'}]}}, 'Three'])
        self.done(self.worker, task, 's1')
        # The tag and the hook each tell once, in their own events.
        self.assertEqual([kind for kind, _ in self.inbox(self.lead, task)], ['plan_step_started', 'plan_step_started'])
        self.done(self.worker, task, 's2')
        self.assertEqual([kind for kind, _ in self.inbox(self.lead, task)], ['plan_step_started', 'plan_step_started', 'plan_step_done'])
