"""Working the steps of a workflow run: the whole life of a run through the step operations, who may call what, the first step's
context and hooks, notices written once, run arguments as records, and policy by role.

The workflow engine is the real one over a synthetic package whose tools run on the local process runtime the step runner opens;
the host's session opener is the fake of the experience tests, shared with the workflow run tests."""
from datetime import timedelta
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace as NS
from unittest.mock import patch

from qorqut_operations.contracts import DomainError, InvocationOptions, new_id

from qorqut.instance_paths import InstancePaths
from qorqut.agents.step_runner import TASK_WORDS, Home
from qorqut.managed_runtime.clients import TAKE_UP_WORK
from qorqut.workflow_runs.steps import WORDS, WorkflowRunHome

from test_workflow_runs import RunCase

NOTE_TEXT = 'Write for customers, not engineers.\n'
MANIFEST = """schema_version: 1
id: step-flow
name: Step flow
description: Synthetic package for the workflow run step tests.
entries:
  - {id: note, kind: instruction, description: A text., when_to_use: Never., path: instructions/note.md}
  - {id: lookup, kind: tool, description: Answers., when_to_use: Never., path: tools/lookup.yaml}
  - {id: say, kind: tool, description: Answers with a text., when_to_use: Never., path: tools/say.yaml}
  - {id: verify, kind: tool, description: Verifies., when_to_use: Never., path: tools/verify.yaml}
  - {id: release-note, kind: workflow, description: Write the release note and send it for review., when_to_use: Never., path: workflows/release-note.yaml}
  - {id: confirm-format, kind: workflow, description: A workflow that proposes a format., when_to_use: Never., path: workflows/confirm-format.yaml}
  - {id: derive-topic, kind: workflow, description: A workflow that asks the agent to derive a topic., when_to_use: Never., path: workflows/derive-topic.yaml}
  - {id: crash, kind: tool, description: Fails., when_to_use: Never., path: tools/crash.yaml}
  - {id: checked, kind: workflow, description: Steps with checks of the runner., when_to_use: Never., path: workflows/checked.yaml}
  - {id: filed, kind: workflow, description: A step finished by a file., when_to_use: Never., path: workflows/filed.yaml}
  - {id: in-chat, kind: workflow, description: Two steps in the agent's own conversation., when_to_use: Never., path: workflows/in-chat.yaml}
"""
TOOL = """schema_version: 1
description: A tool.
runtime: python
code: tools/{name}.py
input_schema: {{type: object}}
output_schema: {{type: object}}
"""
CODE = {
    # What the step in hand needs: the step, why it was asked and the audience the run was given by then.
    'lookup': "import json, sys\np = json.load(sys.stdin)\n"
              "print(json.dumps({'answer': 'found', 'step': p['step_id'], 'purpose': p['purpose'], "
              "'audience': p['arguments'].get('audience')}))\n",
    'crash': "import sys\nsys.exit(3)\n",
    'say': "import json, sys\np = json.load(sys.stdin)\nprint(json.dumps({'text': 'Mind the ' + p['event'] + ' tone.'}))\n",
    # Passes when the output the agent gave says ok.
    'verify': "import json, sys\np = json.load(sys.stdin)\nout = p.get('output')\nok = isinstance(out, dict) and out.get('ok') is True\n"
              "print(json.dumps({'passed': ok, 'feedback': 'fine' if ok else 'The output must say ok.'}))\n",
}
RELEASE_NOTE = """schema_version: 1
id: release-note
description: Write the release note and send it for review.
run:
  session: fresh
  add: Keep the release note short.
output:
  description: The address of the published note.
  schema:
    type: object
    required: [url]
    properties: {url: {type: string}}
    additionalProperties: false
arguments:
  - name: audience
    schema: {type: string, minLength: 1}
    prompt: Who is the release note for?
    acquisition: ask_at_step
    step: draft
steps:
  - id: gather
    instructions: Gather the changes.
    context:
      - {ref: step-flow/note}
      - {tool: step-flow/lookup}
    hooks:
      started: [{text: Begin with the changelog.}, {notify: agent}]
      done: [{tool: step-flow/say}, {notify: coordinator}]
  - id: draft
    instructions: Write the draft for the audience.
    depends_on: [gather]
    check: {kind: tool, tool: step-flow/verify}
    context:
      - {from_step: gather}
      - {tool: step-flow/lookup}
    hooks:
      started: [{text_ref: step-flow/note}]
  - id: approve
    instructions: Have the draft confirmed.
    depends_on: [draft]
    check: {kind: review}
    notify: both
    hooks:
      submitted: [{notify: starter}]
      returned: [{text: Mind the feedback.}]
      approved: [{notify: agent}]
  - id: publish
    instructions: Publish it.
    depends_on: [approve]
    hooks:
      skipped: [{text: Left out.}]
"""
CONFIRM_FORMAT = """schema_version: 1
id: confirm-format
description: A workflow that proposes a format.
arguments:
  - name: format
    schema: {type: string}
    prompt: Short or long?
    acquisition: confirm_default
    default: short
steps:
  - id: only
    instructions: Write it in the format.
"""
DERIVE_TOPIC = """schema_version: 1
id: derive-topic
description: A workflow that asks the agent to derive a topic.
arguments:
  - name: topic
    schema: {type: string, minLength: 1}
    prompt: What is the topic?
    acquisition: derive
    step: only
steps:
  - id: only
    instructions: Write about the topic.
"""
CHECKED = """schema_version: 1
id: checked
description: Steps with checks of the runner.
steps:
  - id: tool
    instructions: Pass a tool that cannot run.
    check: {kind: tool, tool: step-flow/crash}
  - id: next
    instructions: Go on.
    depends_on: [tool]
"""
FILED = """schema_version: 1
id: filed
description: A step finished by a file.
steps:
  - id: report
    instructions: Write the report.
    check: {kind: file}
"""
IN_CHAT = """schema_version: 1
id: in-chat
description: Two steps in the agent's own conversation.
steps:
  - id: first
    instructions: Do the first thing.
    hooks:
      started: [{text: Take it slowly.}]
  - id: second
    instructions: Do the second thing.
    depends_on: [first]
"""
FILES = {'agentic.yaml': MANIFEST, 'instructions/note.md': NOTE_TEXT, 'workflows/release-note.yaml': RELEASE_NOTE,
         'workflows/confirm-format.yaml': CONFIRM_FORMAT, 'workflows/derive-topic.yaml': DERIVE_TOPIC,
         'workflows/in-chat.yaml': IN_CHAT, 'workflows/checked.yaml': CHECKED, 'workflows/filed.yaml': FILED,
         **{f'tools/{name}.py': code for name, code in CODE.items()}, **{f'tools/{name}.yaml': TOOL.format(name=name) for name in CODE}}
NOTE, LOOKUP, SAY = 'step-flow/note', 'step-flow/lookup', 'step-flow/say'
FLOW, FORMAT, TOPIC, CHAT, CHECKED_FLOW = ('step-flow/release-note', 'step-flow/confirm-format', 'step-flow/derive-topic',
                                           'step-flow/in-chat', 'step-flow/checked')
FILED_FLOW = 'step-flow/filed'


class StepCase(RunCase):
    """The workflow run fixtures with a package whose workflows have every step field. Holds no test of its own."""

    def setUp(self):
        super().setUp()
        self.layer.authoring.import_package({'actor_id': 'tests', 'actor_kind': 'host', 'reason': 'workflow run step tests'},
                                            'step-flow', {'files': [{'path': path, 'content': text} for path, text in FILES.items()]})

    # ----- calls -----------------------------------------------------------------------------------------------------------

    def done(self, run, step, *, ctx=None, **more):
        return self.ok('workflow_step_done', {'run_id': run, 'step_id': step, **more}, ctx=ctx or self.worker_ctx)

    def confirm(self, run, step, approved, *, ctx=None, **more):
        return self.ok('workflow_step_confirm', {'run_id': run, 'step_id': step, 'approved': approved, **more}, ctx=ctx or self.lead_ctx)

    def skip(self, run, step, reason='Not needed', *, ctx=None):
        return self.ok('workflow_step_skip', {'run_id': run, 'step_id': step, 'reason': reason}, ctx=ctx or self.lead_ctx)

    def supply(self, run, arguments, *, ctx=None):
        return self.ok('workflow_run_supply', {'run_id': run, 'arguments': arguments}, ctx=ctx or self.worker_ctx)

    def get(self, run, ctx=None):
        return self.ok('workflow_run_get', {'run_id': run}, ctx=ctx or self.worker_ctx)

    # ----- what happened ---------------------------------------------------------------------------------------------------

    def step_of(self, run, step_id):
        return next(step for step in self.engine(run)['steps'] if step['id'] == step_id)

    def data(self, run, step_id, kind=None):
        return [(record['kind'], record['data']) for record in self.step_of(run, step_id)['data'] if kind in (None, record['kind'])]

    def told(self, to=None, kind=None):
        """The step events written: ``(type, summary)`` in order, to the agent ``to`` when it is named."""
        found = []
        for event_type, summary, delivered in self.events():
            if not event_type.startswith('workflow_step_') or (kind and kind not in event_type.split(',')):
                continue
            if to is None or (to, 1) in delivered:
                found.append((event_type, summary))
        return found

    def running(self, workflow=FLOW, agent=None, **more):
        """A run asked for by Ordubashy and started (in a fresh conversation, or in the agent's own)."""
        return self.started(workflow, agent, ctx=self.lead_ctx, **more)


class LifeTests(StepCase):
    def test_a_run_is_worked_from_its_request_to_its_finish(self):
        # The lead asks for the run; the engine run exists and its first step has been begun already.
        run = self.request(FLOW, ctx=self.lead_ctx)['id']
        self.assertEqual((self.record(run)['state'], self.record(run)['session']), ('queued', 'fresh'))
        self.assertEqual(self.data(run, 'gather', 'context'), [('context', {'index': 1, 'tool': LOOKUP,
                         'value': {'answer': 'found', 'step': 'gather', 'purpose': 'context', 'audience': None}})])
        self.assertEqual([(kind, item['text']) for kind, item in self.data(run, 'gather', 'hook')], [('hook', 'Begin with the changelog.')])
        # The agent is told by a notify action; the text is no inbox event, the agent reads it as a note of the step in hand.
        self.assertEqual([kind for kind, _ in self.told(self.worker)], ['workflow_step_started'])
        self.assertEqual(self.told(kind='workflow_step_note'), [])

        # A fresh run starts only once the worker has no Task in progress; its kickoff carries the added text.
        task = self.give_task(self.worker)
        self.pass_(); self.pass_()
        self.assertEqual((self.opener.opened, self.record(run)['state']), ([], 'queued'))
        self.end_task(task)
        self.pass_(); self.pass_()
        self.assertEqual(self.record(run)['state'], 'running')
        self.assertIn('Keep the release note short.', self.opener.opened[0]['text'].splitlines())

        # The first read shows step 1 with its context and the started note. The argument asked at a later step is not asked yet.
        first = self.get(run)
        self.assertEqual([(step['id'], step['state'], step.get('current')) for step in first['steps']],
                         [('gather', 'pending', True), ('draft', 'pending', None), ('approve', 'pending', None), ('publish', 'pending', None)])
        gather = first['steps'][0]
        self.assertEqual(gather['notes'], ['Begin with the changelog.'])
        self.assertEqual([(item['source'], item.get('state')) for item in gather['context']], [('ref', None), ('tool', 'recorded')])
        self.assertEqual(gather['context'][0]['text'], NOTE_TEXT)
        self.assertEqual(first['next_step'], {key: gather[key] for key in ('id', 'text', 'context', 'notes')})
        self.assertEqual((first['finished'], 'argument_requests' in first, first['workflow']['output_description']),
                         (False, False, 'The address of the published note.'))

        # Step 1 is done with an output. Its done hooks hand a text to the caller and tell the coordinator once.
        answered = self.done(run, 'gather', note='Gathered.', output={'changes': 3})
        self.assertEqual(answered['notes'], [{'step_id': 'gather', 'event': 'done', 'text': 'Mind the done tone.'}])
        self.assertEqual(self.step_of(run, 'gather')['output'], {'changes': 3})
        self.assertEqual([kind for kind, _ in self.told(self.lead, 'workflow_step_done')], ['workflow_step_done'])
        # The next step waits for the argument asked there: nothing of it is run, and the answer says what it needs.
        self.assertEqual((answered['next_step']['id'], 'context' in answered['next_step'], answered['finished']), ('draft', False, False))
        self.assertIn('audience (Who is the release note for?)', answered['hint'])
        self.assertIn('workflow_run_supply', answered['hint'])
        self.assertEqual(self.data(run, 'draft'), [])
        self.refused('workflow_step_done', {'run_id': run, 'step_id': 'draft'}, ctx=self.worker_ctx, says='audience')

        # Supplying it begins the step: its context tool sees the argument, and its started text reaches the agent.
        supplied = self.supply(run, {'audience': 'customers'})
        self.assertEqual(supplied['supplied'], ['audience'])
        self.assertEqual(self.engine(run)['arguments']['audience']['source'], 'run agent')
        self.assertEqual(supplied['notes'], [{'step_id': 'draft', 'event': 'started', 'text': NOTE_TEXT}])
        self.assertEqual(self.data(run, 'draft', 'context')[0][1]['value']['audience'], 'customers')
        self.assertEqual([item['source'] for item in supplied['next_step']['context']], ['step', 'tool'])
        self.assertEqual(supplied['next_step']['context'][0]['output'], {'changes': 3})
        # The same arguments again change nothing and hand nothing over again.
        again = self.supply(run, {'audience': 'customers'})
        self.assertNotIn('notes', again)
        self.assertEqual(len(self.data(run, 'draft')), 2)

        # A tool check: a failed verdict leaves the step open with its feedback; the output that passes finishes it.
        failed = self.done(run, 'draft', output={'ok': False})
        self.assertEqual((failed['steps'][1]['state'], failed['next_step']['id']), ('active', 'draft'))
        self.assertIn('The output must say ok.', failed['hint'])
        passed = self.done(run, 'draft', output={'ok': True, 'text': 'A short note.'})
        self.assertEqual((passed['steps'][1]['state'], passed['next_step']['id']), ('completed', 'approve'))
        self.assertEqual(self.step_of(run, 'draft')['output'], {'ok': True, 'text': 'A short note.'})
        # The step tagged notify: both is announced to the coordinator when it becomes the step in hand.
        self.assertEqual([kind for kind, _ in self.told(self.lead, 'workflow_step_started')], ['workflow_step_started'])

        # A review check: the agent's call hands the step in and tells the coordinator; the lead reads it and sends it back once.
        handed = self.done(run, 'approve', note='Please look.')
        self.assertEqual((handed['steps'][2]['awaiting_review'], handed['next_step']), (True, None))
        self.assertIn('waits for Ordubashy', handed['hint'])
        self.assertEqual(len(self.told(self.lead, 'workflow_step_submitted')), 2)        # the standing notice and the hook's notify
        seen = self.get(run, ctx=self.lead_ctx)
        self.assertEqual((seen['steps'][2]['awaiting_review'], seen['next_step']), (True, None))
        self.refused('workflow_step_done', {'run_id': run, 'step_id': 'approve'}, ctx=self.worker_ctx, says='already waits')
        returned = self.confirm(run, 'approve', False, feedback='Shorter, please.')
        self.assertEqual(returned['steps'][2]['feedback'], 'Shorter, please.')
        self.assertIn('Shorter, please.', returned['hint'])
        self.assertEqual([kind for kind, _ in self.told(self.worker, 'workflow_step_returned')], ['workflow_step_returned'])
        # The text of the returned hook reaches the agent by its inbox, and shows as a note of the step in hand.
        self.assertEqual([summary for kind, summary in self.told(self.worker, 'workflow_step_note')], ['Mind the feedback.'])
        self.assertEqual(self.get(run)['steps'][2]['notes'], ['Mind the feedback.'])
        self.done(run, 'approve', note='Shorter now.')
        approved = self.confirm(run, 'approve', True)
        self.assertEqual((approved['steps'][2]['state'], approved['next_step']['id']), ('completed', 'publish'))
        self.assertEqual(len(self.told(self.worker, 'workflow_step_approved')), 2)       # the standing notice and the hook's notify

        # Finishing is refused while a step is open, and for an output the workflow does not take; then accepted.
        self.refused('workflow_run_finish', {'run_id': run, 'summary': 'Done.'}, ctx=self.worker_ctx, says='publish')
        skipped = self.skip(run, 'publish', 'It is published by hand.')
        self.assertEqual((skipped['finished'], skipped['next_step']), (True, None))
        self.assertIn('workflow_run_finish', skipped['hint'])
        self.assertIn('The output is: The address of the published note.', skipped['hint'])
        self.assertEqual([kind for kind, _ in self.told(self.worker, 'workflow_step_skipped')], [])
        self.assertEqual([summary for kind, summary in self.told(self.worker, 'workflow_step_note')][-1], 'Left out.')
        self.refused('workflow_run_finish', {'run_id': run, 'summary': 'Done.', 'output': {'url': 5}}, ctx=self.worker_ctx, says='url')
        self.assertEqual(self.events('workflow_run_finished'), [])
        done = self.ok('workflow_run_finish', {'run_id': run, 'summary': 'Published.', 'output': {'url': 'https://example.test/note'}},
                       ctx=self.worker_ctx)['run']
        self.assertEqual((done['state'], done['result']['output']), ('done', {'url': 'https://example.test/note'}))
        self.assertEqual(self.engine(run)['output'], {'url': 'https://example.test/note'})
        (kind, summary, delivered), = self.events('workflow_run_finished')
        self.assertEqual(delivered, [(self.lead, 1)])
        self.assertIn('Published.', summary)

        # The agent's conversation is replaced by a fresh one once it is idle, as after any fresh run.
        self.pass_(); self.pass_()
        self.assertEqual(self.opener.opened[-1]['text'], TAKE_UP_WORK)
        self.assertEqual(self.record(run)['closed_at'] is not None, True)


class AuthorityTests(StepCase):
    def test_the_runs_agent_and_the_lead_work_its_steps_and_no_other_agent_does(self):
        run = self.running(CHAT)
        # Another worker is refused every tool; so is a worker for the lead's decisions; a delegated identity is refused outright.
        for name, args in (('workflow_step_done', {'step_id': 'first'}), ('workflow_run_supply', {'arguments': {'a': 1}})):
            self.refused(name, {'run_id': run, **args}, ctx=self.other, code='forbidden', says='another agent')
        decisions = (('workflow_step_confirm', {'step_id': 'first', 'approved': True}), ('workflow_step_skip', {'step_id': 'first', 'reason': 'x'}))
        for name, args in decisions:
            self.refused(name, {'run_id': run, **args}, ctx=self.worker_ctx, code='forbidden', says="Ordubashy's or the owner's decision")
            self.refused(name, {'run_id': run, **args}, ctx=self.other, code='forbidden', says="Ordubashy's or the owner's decision")
        for ctx in (self.delegated(self.worker_ctx), self.delegated(self.lead_ctx)):
            for name, args in (('workflow_step_done', {'step_id': 'first'}), *decisions):
                self.assertEqual(self.call(name, {'run_id': run, **args}, ctx=ctx).status, 'error', name)
        self.assertEqual(self.step_of(run, 'first')['state'], 'pending')
        # The run's agent marks its step done; Ordubashy and the owner mark steps done in the same way.
        self.assertEqual(self.done(run, 'first')['steps'][0]['state'], 'completed')
        self.assertEqual(self.done(run, 'second', ctx=self.lead_ctx)['finished'], True)
        # The owner is the lead too: through the same operations.
        again = self.running(CHAT, self.other.principal_id)
        self.done(again, 'first', ctx=self.owner_ctx)
        self.skip(again, 'second', ctx=self.owner_ctx)
        self.assertEqual([step['state'] for step in self.engine(again)['steps']], ['completed', 'skipped'])
        self.assertEqual(self.step_of(again, 'first')['completed_by']['actor_kind'], 'owner')

    def test_the_learning_applier_works_its_run_like_a_worker(self):
        applier = self.applier.principal_id
        run = self.running(CHAT, applier)
        self.assertEqual(self.done(run, 'first', ctx=self.applier)['next_step']['id'], 'second')
        self.refused('workflow_step_confirm', {'run_id': run, 'step_id': 'second', 'approved': True}, ctx=self.applier, code='forbidden')
        self.refused('workflow_step_done', {'run_id': run, 'step_id': 'second'}, ctx=self.worker_ctx, code='forbidden')

    def test_a_run_that_is_not_running_takes_no_step_action_from_anyone(self):
        first = self.running(CHAT, self.other.principal_id)
        running = self.running(CHAT)
        queued = self.request(CHAT)['id']                  # waits behind the worker's running run
        cancelled = self.running(CHAT, self.applier.principal_id)
        self.ok('workflow_run_cancel', {'run_id': cancelled}, ctx=self.lead_ctx)
        self.assertEqual((self.record(queued)['state'], self.record(running)['state']), ('queued', 'running'))
        for ctx, run in ((self.worker_ctx, queued), (self.lead_ctx, queued), (self.applier, cancelled), (self.lead_ctx, cancelled)):
            self.refused('workflow_step_done', {'run_id': run, 'step_id': 'first'}, ctx=ctx, code='invalid_transition', says='not running')
            self.refused('workflow_run_supply', {'run_id': run, 'arguments': {'a': 1}}, ctx=ctx, code='invalid_transition', says='not running')
        self.refused('workflow_step_skip', {'run_id': queued, 'step_id': 'first', 'reason': 'x'}, ctx=self.lead_ctx,
                     code='invalid_transition', says='until it starts')
        self.done(first, 'first', ctx=self.other)
        self.done(first, 'second', ctx=self.other)
        self.ok('workflow_run_finish', {'run_id': first, 'summary': 'Done.'}, ctx=self.other)
        self.refused('workflow_step_done', {'run_id': first, 'step_id': 'first'}, ctx=self.other, code='invalid_transition', says='done')
        self.assertEqual(self.step_of(queued, 'first')['state'], 'pending')

    def test_a_step_is_refused_in_words_the_caller_can_act_on(self):
        run = self.running(CHAT)
        self.refused('workflow_step_done', {'run_id': run, 'step_id': 'second'}, ctx=self.worker_ctx, says='comes after step first')
        self.refused('workflow_step_done', {'run_id': run, 'step_id': 'nowhere'}, ctx=self.worker_ctx, code='not_found', says='no such step')
        self.refused('workflow_step_confirm', {'run_id': run, 'step_id': 'first', 'approved': True}, ctx=self.lead_ctx,
                     says='does not wait for confirmation')
        self.refused('workflow_step_confirm', {'run_id': run, 'step_id': 'first', 'approved': False}, ctx=self.lead_ctx, says='feedback')
        self.refused('workflow_step_done', {'run_id': 'no-such-run', 'step_id': 'first'}, ctx=self.worker_ctx, code='not_found')
        self.done(run, 'first')
        # The same call again is the call that was made (nothing changes); another call on the finished step is refused.
        self.done(run, 'first')
        self.refused('workflow_step_done', {'run_id': run, 'step_id': 'first', 'note': 'Once more.'}, ctx=self.worker_ctx,
                     says='already completed')
        self.refused('workflow_step_skip', {'run_id': run, 'step_id': 'first', 'reason': 'x'}, ctx=self.lead_ctx, says='already completed')
        self.done(run, 'second')
        self.refused('workflow_step_skip', {'run_id': run, 'step_id': 'second', 'reason': 'x'}, ctx=self.lead_ctx,
                     says='Every step of this run is finished')


class CurrentSessionTests(StepCase):
    def test_a_run_in_the_agents_own_conversation_is_worked_the_same_way(self):
        run = self.running(CHAT)
        self.assertEqual((self.record(run)['session'], self.opener.opened), ('current', []))
        (kind, _, delivered), = self.events('workflow_run_assigned')
        self.assertEqual((kind, delivered), ('workflow_run_assigned', [(self.worker, 1)]))
        # The started text of the first step was recorded when the run was asked for; the agent reads it as a note.
        shown = self.get(run)
        self.assertEqual((shown['steps'][0]['notes'], shown['next_step']['notes']), (['Take it slowly.'], ['Take it slowly.']))
        self.assertEqual(self.told(), [])
        first = self.done(run, 'first', note='Done.')
        self.assertNotIn('notes', first)
        self.assertEqual((first['next_step']['id'], first['finished'], 'hint' in first), ('second', False, False))
        last = self.done(run, 'second')
        self.assertEqual((last['finished'], last['next_step']), (True, None))
        self.assertIn('Call workflow_run_finish with a summary and the output.', last['hint'])
        self.assertEqual(self.get(run)['hint'], last['hint'])
        # The lead reads the same run and is told who finishes it.
        self.assertIn('The agent finishes the run', self.get(run, ctx=self.lead_ctx)['hint'])
        self.ok('workflow_run_finish', {'run_id': run, 'summary': 'Done.'}, ctx=self.worker_ctx)
        self.assertEqual(self.record(run)['state'], 'done')


class NoticeTests(StepCase):
    def test_a_repeated_call_runs_and_tells_nothing_twice(self):
        run = self.running()
        self.done(run, 'gather', output={'changes': 1})
        before = (self.events(), self.data(run, 'gather'), len(self.engine(run)['events']))
        self.done(run, 'gather', output={'changes': 1})
        self.assertEqual((self.events(), self.data(run, 'gather'), len(self.engine(run)['events'])), before)
        self.supply(run, {'audience': 'customers'})
        marked = (self.events(), self.data(run, 'draft'))
        self.supply(run, {'audience': 'customers'})
        self.assertEqual((self.events(), self.data(run, 'draft')), marked)
        for _ in range(2):
            self.done(run, 'draft', output={'ok': True})
        self.assertEqual(len(self.told(self.lead, 'workflow_step_started')), 1)
        self.done(run, 'approve')
        self.done(run, 'approve')
        self.assertEqual(len(self.told(self.lead, 'workflow_step_submitted')), 2)
        self.confirm(run, 'approve', True)
        self.confirm(run, 'approve', True)
        self.assertEqual(len(self.told(self.worker, 'workflow_step_approved')), 2)

    def test_the_first_steps_hooks_run_once_however_many_times_the_run_is_read_and_started(self):
        run = self.request(FLOW, ctx=self.lead_ctx)['id']
        recorded = (self.data(run, 'gather'), self.told(self.worker))
        for _ in range(3):
            self.get(run)
            self.pass_(); self.pass_()
        self.assertEqual((self.data(run, 'gather'), self.told(self.worker)), recorded)
        self.assertEqual(self.record(run)['state'], 'running')
        self.done(run, 'gather')
        self.assertEqual(len(self.data(run, 'gather', 'hook')), 2)       # the started text, and the text the done tool answered

    def test_the_coordinator_is_told_to_decide_with_the_workflow_tool_and_a_decided_or_cancelled_step_no_longer_waits(self):
        flow = self.running(FLOW, self.applier.principal_id)
        self.done(flow, 'gather', ctx=self.applier)
        self.supply(flow, {'audience': 'all'}, ctx=self.applier)
        self.done(flow, 'draft', ctx=self.applier, output={'ok': True})
        self.done(flow, 'approve', ctx=self.applier)
        summaries = [summary for kind, summary in self.told(self.lead, 'workflow_step_submitted')]
        self.assertTrue(any('workflow_step_confirm' in summary for summary in summaries), summaries)
        self.assertFalse(any('tasks_step_confirm' in summary for summary in summaries), summaries)
        waiting = lambda: self.pending(self.lead, 'workflow_step_submitted')
        self.assertGreater(waiting(), 0)
        self.confirm(flow, 'approve', True)
        self.assertEqual(waiting(), 0)
        # A run cancelled with a step waiting settles what told the coordinator of it.
        other = self.running(FLOW, self.other.principal_id)
        self.done(other, 'gather', ctx=self.other)
        self.supply(other, {'audience': 'all'}, ctx=self.other)
        self.done(other, 'draft', ctx=self.other, output={'ok': True})
        self.done(other, 'approve', ctx=self.other)
        self.assertGreater(waiting(), 0)
        self.ok('workflow_run_cancel', {'run_id': other}, ctx=self.lead_ctx)
        self.assertEqual(waiting(), 0)

    def test_a_step_sent_back_tells_the_agent_the_feedback_first_and_a_cut_one_names_the_tool_that_shows_it_in_full(self):
        run = self.running()
        self.done(run, 'gather')
        self.supply(run, {'audience': 'customers'})
        self.done(run, 'draft', output={'ok': True})
        self.done(run, 'approve', note='Please look.')
        returned = lambda: [summary for _, summary in self.told(self.worker, 'workflow_step_returned')]
        # A feedback that fits is told whole, after the step's name, without the step's text.
        self.confirm(run, 'approve', False, feedback='Shorter, please.')
        self.assertEqual(returned(), ['Step approve of "Write the release note and send it for review." was sent back. '
                                      'Feedback: Shorter, please. Fix it and mark the step done again.'])
        # One that does not fit has the room of the summary and the notice ends by saying where it is in full.
        self.done(run, 'approve', note='Shorter now.')
        feedback = ' '.join(f'Point {number} of the feedback.' for number in range(1, 31))
        self.assertTrue(500 < len(feedback) <= 1000, len(feedback))
        self.confirm(run, 'approve', False, feedback=feedback)
        summary = returned()[-1]
        self.assertTrue(summary.startswith('Step approve of "Write the release note and send it for review." was sent back. '
                                           'Feedback: Point 1 of the feedback. Point 2 '), summary)
        self.assertTrue(summary.endswith('… Fix it and mark the step done again. The feedback is cut short; workflow_run_get shows it in full.'),
                        summary)
        self.assertNotIn('Have the draft confirmed', summary)
        self.assertTrue(490 < len(summary) <= 500, len(summary))
        self.assertNotIn('tasks_get', summary)
        # That tool does show it in full.
        self.assertEqual(self.get(run)['steps'][2]['feedback'], feedback)

    def pending(self, agent, kind):
        """How many step events of this kind still wait, unacknowledged, for the agent."""
        with self.runtime.database.read() as uow:
            return uow.connection.execute(
                "SELECT COUNT(*) FROM inbox_deliveries d JOIN inbox_events e ON e.id=d.event_id WHERE e.source_type='workflow_runs' "
                "AND d.agent_id=? AND d.acknowledged_at IS NULL AND e.event_type LIKE ?", (agent, f'%{kind}%')).fetchone()[0]


class CheckTests(StepCase):
    def test_a_tool_that_cannot_run_blocks_plainly_and_the_lead_can_still_skip_the_step(self):
        run = self.running(CHECKED_FLOW)
        blocked = self.done(run, 'tool', output={'any': 'thing'})
        self.assertEqual((blocked['steps'][0]['state'], blocked['next_step']['id']), ('active', 'tool'))
        self.assertIn('could not be checked', blocked['hint'])
        self.assertIn('ask Ordubashy to skip it', blocked['hint'])
        self.skip(run, 'tool', 'The check cannot run.')
        self.assertEqual(self.get(run)['next_step']['id'], 'next')


    def test_a_file_check_looks_only_in_the_callers_own_agent_folder_for_a_run_has_no_project_folder(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        base = Path(folder.name).resolve()
        self.runtime.paths = InstancePaths(base, {})
        own, theirs = base / 'operations' / 'agents' / self.worker, base / 'operations' / 'agents' / self.other.principal_id
        for place in (own, theirs, base / 'operations' / 'projects' / 'alpha'):
            place.mkdir(parents=True)
        (theirs / 'report.md').write_text('Not mine.')
        (base / 'operations' / 'projects' / 'alpha' / 'report.md').write_text('A project file.')
        run = self.running(FILED_FLOW)
        asked = lambda path=None, ctx=None: self.call('workflow_step_done', {'run_id': run, 'step_id': 'report', **(
            {'evidence': {'path': path}} if path else {})}, ctx=ctx or self.worker_ctx)
        self.assertIn('evidence.path', asked().error['message'])
        mine = f'agents/{self.worker}/report.md'
        self.assertIn('No file exists', asked(mine).error['message'])
        (own / 'report.md').write_text('')
        self.assertIn('which is empty', asked(mine).error['message'])
        # Another agent's folder and a project's folder are refused alike: a run has only the agent's own.
        for path in (f'agents/{self.other.principal_id}/report.md', 'projects/alpha/report.md'):
            message = asked(path).error['message']
            self.assertIn(f'is finished by a file in your own agent folder; {path} is not in it. Put the file there', message)
            self.assertNotIn('Task', message)
        self.assertEqual(self.step_of(run, 'report')['state'], 'pending')
        (own / 'report.md').write_text('Three quotes.')
        self.assertEqual(asked(mine).status, 'ok')
        self.assertEqual(self.step_of(run, 'report')['output'], {'check': 'file', 'path': mine})


class WordsTests(StepCase):
    """What the step runner's refusals and notices say to a workflow run's agent and lead: nothing of Tasks or plans, where a
    run has none. The Task's own phrases stay as they were (the Task plan tests pin them)."""

    def setUp(self):
        super().setUp()
        self.home = WorkflowRunHome(self.operations.steps, self.record(self.running(CHAT)))

    def verify(self, check, arguments=None, *, row=None, status='working'):
        """What a check of the step runner answers for this run when the Signoff is ``row`` and the other Task is ``status``."""
        runner = self.operations.steps.runner
        app = NS(database=self.operations.app.database, authorize=lambda *args, **kwargs: None, registry=NS(get=lambda name: name),
                 signoffs=NS(_context=lambda ctx, uow: NS(project_id=None), _row=lambda reader, target, uow: row))
        tasks = NS(require=lambda ctx, uow, target: {'status': status})
        with patch.object(runner, 'app', app), patch.object(runner, 'runtime', NS(domains=NS(tasks=tasks))):
            try:
                return runner.verify(self.home, self.worker_ctx, arguments or {}, {'id': 'pay', 'check': check})
            except DomainError as error:
                return error.message

    def test_the_task_homes_phrases_are_the_runners_defaults_and_a_run_words_its_own(self):
        self.assertIs(Home.words, TASK_WORDS)
        self.assertEqual(TASK_WORDS, {
            'meanwhile': 'Go on with your next Task meanwhile',
            'folders': "a file in your own agent folder or the Task's project folder", 'not_in': 'is not in either',
            'release_named': 'Only the coordinator releases the step: by skipping it, or with a plan that names another Signoff',
            'go_on': 'Go on with the plan.', 'read_in_full': 'tasks_get'})
        self.assertIs(WorkflowRunHome.words, WORDS)
        self.assertEqual(WORDS['read_in_full'], 'workflow_run_get')
        self.assertEqual(set(WORDS), set(TASK_WORDS))
        self.assertEqual([key for key in WORDS if WORDS[key] == TASK_WORDS[key]], [])

    def test_a_signoff_the_owner_has_not_answered_does_not_send_the_agent_to_its_next_task(self):
        message = self.verify({'kind': 'signoff'}, {'evidence': {'signoff_id': 'S1'}}, row={'superseded_by_id': None, 'state': 'pending'})
        self.assertIn('it is pending. Go on with the other steps of this run, or wait', message)
        self.assertNotIn('Task', message)

    def test_another_task_that_is_not_done_does_not_send_the_agent_to_its_next_task(self):
        message = self.verify({'kind': 'task'}, {'evidence': {'task_id': 'T9'}}, status='working')
        self.assertIn('it is working. Go on with the other steps of this run, or wait', message)
        self.assertNotIn('next Task', message)

    def test_a_signoff_the_workflow_names_is_released_by_skipping_the_step_not_by_a_plan(self):
        for row in ({'superseded_by_id': 'S2', 'state': 'approved'}, {'superseded_by_id': None, 'state': 'rejected'}):
            message = self.verify({'kind': 'signoff', 'signoff_id': 'S1'}, row=row)
            self.assertTrue(message.endswith('Only the coordinator releases the step, by skipping it'), message)
            self.assertNotIn('plan', message)
        # One named as evidence can name another, as before.
        message = self.verify({'kind': 'signoff'}, {'evidence': {'signoff_id': 'S1'}}, row={'superseded_by_id': 'S2', 'state': 'approved'})
        self.assertTrue(message.endswith('Name another Signoff as evidence, or ask the coordinator to skip the step'), message)

    def test_a_step_confirmed_or_skipped_after_it_was_handed_in_tells_the_agent_to_go_on_with_the_run(self):
        run = self.running(FLOW, self.applier.principal_id)
        self.done(run, 'gather', ctx=self.applier)
        self.supply(run, {'audience': 'all'}, ctx=self.applier)
        self.done(run, 'draft', ctx=self.applier, output={'ok': True})
        self.done(run, 'approve', ctx=self.applier)
        self.confirm(run, 'approve', True)
        other = self.running(FLOW, self.other.principal_id)
        self.done(other, 'gather', ctx=self.other)
        self.supply(other, {'audience': 'all'}, ctx=self.other)
        self.done(other, 'draft', ctx=self.other, output={'ok': True})
        self.done(other, 'approve', ctx=self.other)
        self.skip(other, 'approve', 'Not needed after all.')
        for kind, ending in (('workflow_step_approved', 'was confirmed'), ('workflow_step_skipped', 'was skipped and no longer waits')):
            # The standing notice, not a hook's notify that may also say the step was confirmed.
            summaries = [summary for event, summary in self.told(kind=kind) if ending in summary]
            self.assertEqual(len([summary for summary in summaries if summary.endswith('Go on with the run.')]), 1, summaries)
            self.assertFalse([summary for summary in summaries if 'plan' in summary], summaries)


class OutputTests(StepCase):
    def test_the_output_of_a_step_is_any_json_value_up_to_the_limit_and_becomes_the_steps_output(self):
        run = self.running(CHAT)
        # A value over 64,000 characters when written as JSON is refused and nothing is recorded.
        self.refused('workflow_step_done', {'run_id': run, 'step_id': 'first', 'output': 'x' * 64000}, ctx=self.worker_ctx,
                     says='longer than 64,000 characters')
        self.assertEqual(self.step_of(run, 'first')['state'], 'pending')
        # One that fits exactly is taken, and a later step reads it as its context.
        edge = 'x' * 63998
        self.assertEqual(len(json.dumps(edge)), 64000)
        self.done(run, 'first', output=edge)
        self.assertEqual(self.step_of(run, 'first')['output'], edge)
        for value in ({'a': [1, None]}, [1, 2], 'text', 7, True):
            other = self.running(CHAT, self.other.principal_id)
            self.done(other, 'first', ctx=self.other, output=value)
            self.assertEqual(self.step_of(other, 'first')['output'], value)
            self.done(other, 'second', ctx=self.other)
            self.ok('workflow_run_finish', {'run_id': other, 'summary': 'Done.'}, ctx=self.other)

    def test_a_step_handed_in_for_review_keeps_the_output_it_was_handed_in_with(self):
        run = self.running(FLOW)
        self.done(run, 'gather')
        self.supply(run, {'audience': 'all'})
        self.done(run, 'draft', output={'ok': True})
        self.done(run, 'approve', output={'text': 'For review.'})
        self.confirm(run, 'approve', True)
        self.assertEqual(self.step_of(run, 'approve')['output'], {'text': 'For review.'})
        # A step with no output given records what the runner records for its check.
        self.assertEqual(self.step_of(run, 'gather')['output'], None)

    def test_the_lead_may_give_an_output_when_completing_a_step_outright(self):
        run = self.running(FLOW)
        self.done(run, 'gather')
        self.supply(run, {'audience': 'all'})
        self.done(run, 'draft', output={'ok': True})
        self.done(run, 'approve', ctx=self.lead_ctx, output={'text': 'Fine as it is.'})
        self.assertEqual((self.step_of(run, 'approve')['state'], self.step_of(run, 'approve')['output']), ('completed', {'text': 'Fine as it is.'}))


class ArgumentTests(StepCase):
    def test_a_request_gives_an_argument_as_a_record_and_a_confirmation_is_the_requesters(self):
        self.refused('workflow_run_request', {'workflow': FORMAT, 'agent_id': self.worker}, ctx=self.lead_ctx, says='format (Short or long?)')
        # The value alone is not a confirmation.
        self.refused('workflow_run_request', {'workflow': FORMAT, 'agent_id': self.worker, 'arguments': {'format': 'short'}},
                     ctx=self.lead_ctx, says='confirm')
        run = self.request(FORMAT, ctx=self.lead_ctx, arguments={'format': {'value': 'long', 'confirmed': True}})
        argument = self.engine(run['id'])['arguments']['format']
        self.assertEqual((argument['value'], argument['source'], argument['confirmed']), ('long', 'run request', True))
        self.assertEqual(run['arguments'], {'format': {'value': 'long', 'confirmed': True}})

    def test_a_schedule_takes_the_same_records_and_refuses_what_a_request_would(self):
        self.refused('workflow_schedule_set', {'workflow': FORMAT, 'agent_id': self.worker, 'cron': '0 3 * * *',
                                               'arguments': {'format': 'short'}}, ctx=self.lead_ctx, says='must be confirmed')
        self.refused('workflow_schedule_set', {'workflow': FORMAT, 'agent_id': self.worker, 'cron': '0 3 * * *',
                                               'arguments': {'format': {'value': 'short', 'confirmed': 'yes'}}}, ctx=self.lead_ctx,
                     says='true or false')
        made = self.ok('workflow_schedule_set', {'workflow': FORMAT, 'agent_id': self.worker, 'cron': '* * * * *',
                                                 'arguments': {'format': {'value': 'long', 'confirmed': True}}}, ctx=self.lead_ctx)['schedule']
        self.assertEqual(made['arguments'], {'format': {'value': 'long', 'confirmed': True}})
        queued, = self.due()
        self.step()
        argument = self.engine(queued)['arguments']['format']
        self.assertEqual((self.record(queued)['state'], argument['value'], argument['confirmed']), ('queued', 'long', True))

    def test_an_argument_to_derive_needs_a_note_and_the_source_says_who_gave_it(self):
        run = self.running(TOPIC)
        self.assertEqual(self.get(run)['argument_requests'], [{'name': 'topic', 'prompt': 'What is the topic?'}])
        refused = self.refused('workflow_run_supply', {'run_id': run, 'arguments': {'topic': 'cats'}}, ctx=self.worker_ctx, says='derivation note')
        self.assertEqual(refused['code'], 'validation_error')
        self.assertEqual(self.refused('workflow_step_done', {'run_id': run, 'step_id': 'only'}, ctx=self.worker_ctx, says='topic')['code'],
                         'validation_error')
        supplied = self.supply(run, {'topic': {'value': 'cats', 'note': 'From the brief.'}})
        argument = self.engine(run)['arguments']['topic']
        self.assertEqual((argument['value'], argument['note'], argument['source']), ('cats', 'From the brief.', 'run agent'))
        self.assertEqual((supplied['hint'] if 'hint' in supplied else None, supplied['next_step']['id']), (None, 'only'))
        self.assertEqual(self.get(run).get('argument_requests'), None)
        # A lead gives one too, recorded as the lead's.
        other = self.running(TOPIC, self.other.principal_id)
        self.supply(other, {'topic': {'value': 'dogs', 'note': 'Ordubashy knows.'}}, ctx=self.lead_ctx)
        self.assertEqual(self.engine(other)['arguments']['topic']['source'], 'run lead')

    def test_a_lead_who_supplies_an_argument_begins_the_step_and_its_text_reaches_the_agent_by_its_inbox_once(self):
        run = self.request(FLOW)['id']                                  # asked for by the owner: the coordinator is the starter
        self.pass_(); self.pass_()
        self.done(run, 'gather')
        before = self.told(self.worker, 'workflow_step_note')
        supplied = self.supply(run, {'audience': 'customers'}, ctx=self.lead_ctx)
        self.assertNotIn('notes', supplied)                              # the caller is not the agent
        notes = [summary for _, summary in self.told(self.worker, 'workflow_step_note')][len(before):]
        self.assertEqual(notes, [NOTE_TEXT.strip()])
        self.assertEqual(self.engine(run)['arguments']['audience']['source'], 'run lead')
        self.supply(run, {'audience': 'customers'}, ctx=self.lead_ctx)
        self.assertEqual(len(self.told(self.worker, 'workflow_step_note')), len(before) + 1)
        self.assertEqual(self.get(run)['steps'][1]['notes'], [NOTE_TEXT])
        # The owner asked, so the coordinator is the starter: his hook's notify reaches him as well as the notice.
        self.done(run, 'draft', output={'ok': True})
        self.done(run, 'approve')
        self.assertEqual(len(self.told(self.lead, 'workflow_step_submitted')), 2)

    def test_what_the_engine_refuses_of_supplied_arguments_is_said_in_plain_words(self):
        run = self.running(FLOW)
        self.done(run, 'gather')
        for arguments, says in (({'nobody': 1}, 'unknown argument'), ({'audience': 5}, 'audience'), ({'audience': {'value': 'x', 'note': 3}}, 'note')):
            refused = self.refused('workflow_run_supply', {'run_id': run, 'arguments': arguments}, ctx=self.worker_ctx, says=says)
            self.assertEqual(refused['code'], 'validation_error')
        self.supply(run, {'audience': 'customers'})
        # An argument that a step consumed is locked.
        self.done(run, 'draft', output={'ok': True})
        self.refused('workflow_run_supply', {'run_id': run, 'arguments': {'audience': 'someone else'}}, ctx=self.worker_ctx, says='locked')
        self.assertEqual(self.engine(run)['arguments']['audience']['value'], 'customers')

    def test_an_object_with_a_value_and_nothing_but_a_note_and_a_confirmation_is_a_record(self):
        from qorqut.workflow_runs.engine import record_of, records
        self.assertEqual(record_of({'value': {'a': 1}, 'note': 'n', 'confirmed': True}), ({'a': 1}, 'n', True))
        self.assertEqual(record_of({'value': 1}), (1, None, None))
        # Any other object, a list or a scalar is the value itself.
        for plain_value in ({'value': 1, 'other': 2}, {'note': 'n'}, [1], 'text', 3, None):
            self.assertEqual(record_of(plain_value), (plain_value, None, None))
        self.assertEqual(records({'a': {'value': 1, 'confirmed': True}, 'b': 2}, 'run agent'),
                         {'a': {'value': 1, 'source': 'run agent', 'confirmed': True}, 'b': {'value': 2, 'source': 'run agent'}})


class ScheduledStartTests(StepCase):
    def test_the_first_step_of_a_scheduled_run_is_begun_when_its_engine_run_is_started(self):
        made = self.ok('workflow_schedule_set', {'workflow': FLOW, 'agent_id': self.worker, 'cron': '* * * * *'}, ctx=self.lead_ctx)['schedule']
        queued, = self.due()
        self.assertIsNone(self.record(queued)['engine_run_id'])
        self.step()
        self.assertEqual([kind for kind, _ in self.data(queued, 'gather')], ['context', 'hook'])
        self.assertEqual([kind for kind, _ in self.told(self.worker)], ['workflow_step_started'])
        self.assertEqual(made['workflow'], FLOW)
        # The outside pass looks again and runs nothing again.
        self.step()
        self.assertEqual(([kind for kind, _ in self.data(queued, 'gather')], len(self.told(self.worker))), (['context', 'hook'], 1))


class PolicyTests(StepCase):
    def decision(self, name, role):
        from qorqut.composition.policy import resolve_operation_policy
        return resolve_operation_policy(name, {}, {}, self.runtime.registry, role_id=role, scope='global').mode

    def test_the_agents_tools_are_the_agents_and_the_coordinators_and_the_decisions_the_coordinators_alone(self):
        roles = ('ordubashy', 'global-worker', 'learning-applier', None)
        for name in ('workflow_step_done', 'workflow_run_supply'):
            self.assertEqual([self.decision(name, role) for role in roles], ['allow', 'allow', 'allow', 'deny'], name)
        for name in ('workflow_step_confirm', 'workflow_step_skip'):
            self.assertEqual([self.decision(name, role) for role in roles], ['allow', 'deny', 'deny', 'deny'], name)
        from qorqut.composition.policy import resolve_operation_policy
        # No role file and no override gives a decision to a worker; a deny is respected.
        self.assertEqual(resolve_operation_policy('workflow_step_confirm', {}, {'workflow_step_confirm': 'allow'}, self.runtime.registry,
                                                  role_id='global-worker', scope='global').mode, 'deny')
        self.assertEqual(resolve_operation_policy('workflow_step_done', {}, {'workflow_step_done': 'deny'}, self.runtime.registry,
                                                  role_id='global-worker', scope='global').mode, 'deny')
