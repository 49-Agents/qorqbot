"""Workflow runs: who may ask for one and who is given one, the two sessions, the queue and its gate, finishing, the close after a
finished fresh run, schedules, and policy by role. The workflow engine is the real one over a synthetic package; the host's
session opener is the fake of the experience tests, shared with the Learning Applier's runs through one driver."""
from datetime import timedelta
from types import SimpleNamespace as NS
from unittest.mock import patch
import json
from pathlib import Path
import tempfile
import unittest

import qorqut_agentic
import yaml
from qorqut_agentic.layer import AgenticLayer
from qorqut_operations.contracts import DomainError, InvocationContext, Principal, new_id

from qorqut.agents.models import AgentProfile
from qorqut.agents.resolver import effective_tool_policy
from qorqut.managed_runtime.clients import TAKE_UP_WORK
from qorqut.schedules.engine import ScheduleEngine
from qorqut.instance_paths import InstancePaths
from qorqut.sessions import store as session_store
from qorqut.sessions.service import Sessions
from qorqut.workflow_runs import access, inbox
from qorqut.workflow_runs.engine import HOST_ACTOR
from qorqut.workflow_runs.operations import WorkflowRunOperations, run_view
from qorqut.workflow_runs.runs import STARTED_BEFORE, WorkflowRuns

from test_experience import SUNDAY, ExperienceCase
from test_sessions_core import FakeChat

MANIFEST = """schema_version: 1
id: run-flows
name: Run flows
description: Synthetic workflows for the workflow run tests.
entries:
  - {id: plain, kind: workflow, description: Two steps in the agent's own conversation., when_to_use: Never., path: workflows/plain.yaml}
  - {id: fresh-with-add, kind: workflow, description: One step in a fresh conversation with added text., when_to_use: Never., path: workflows/fresh-with-add.yaml}
  - {id: fresh-bare, kind: workflow, description: One step in a fresh conversation., when_to_use: Never., path: workflows/fresh-bare.yaml}
  - {id: with-output, kind: workflow, description: One step that hands back a count., when_to_use: Never., path: workflows/with-output.yaml}
  - {id: needs-topic, kind: workflow, description: A workflow that asks for a topic first., when_to_use: Never., path: workflows/needs-topic.yaml}
  - {id: note, kind: instruction, description: A text that is not a workflow., when_to_use: Never., path: instructions/note.md}
"""
PLAIN = """schema_version: 1
id: plain
description: Two steps in the agent's own conversation.
arguments: []
steps:
  - id: first
    instructions: Do the first thing.
  - id: second
    instructions: Do the second thing.
    depends_on: [first]
"""
FRESH_WITH_ADD = """schema_version: 1
id: fresh-with-add
description: One step in a fresh conversation with added text.
arguments: []
run:
  session: fresh
  add: Keep the tone friendly.
steps:
  - id: only
    instructions: Do the thing.
"""
FRESH_BARE = """schema_version: 1
id: fresh-bare
description: One step in a fresh conversation.
arguments: []
run:
  session: fresh
steps:
  - id: only
    instructions: Do the thing.
"""
WITH_OUTPUT = """schema_version: 1
id: with-output
description: One step that hands back a count.
arguments: []
output:
  description: How many were counted.
  schema:
    type: object
    required: [count]
    properties: {count: {type: integer}}
    additionalProperties: false
steps:
  - id: count
    instructions: Count them.
"""
NEEDS_TOPIC = """schema_version: 1
id: needs-topic
description: A workflow that asks for a topic first.
arguments:
  - name: topic
    schema: {type: string, minLength: 1}
    prompt: What is the topic?
    acquisition: ask_before_start
steps:
  - id: only
    instructions: Write about the topic.
"""
PLAIN_REF, FRESH_REF, BARE_REF, OUTPUT_REF, TOPIC_REF = ('run-flows/plain', 'run-flows/fresh-with-add', 'run-flows/fresh-bare',
                                                          'run-flows/with-output', 'run-flows/needs-topic')
STEPS = {'workflows/plain.yaml': PLAIN, 'workflows/fresh-with-add.yaml': FRESH_WITH_ADD, 'workflows/fresh-bare.yaml': FRESH_BARE,
         'workflows/with-output.yaml': WITH_OUTPUT, 'workflows/needs-topic.yaml': NEEDS_TOPIC}


class RunCase(ExperienceCase):
    """The experience fixtures with the workflow engine, the tools of workflow runs and a worker added. Holds no test of its own."""

    def setUp(self):
        super().setUp()
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        base = Path(folder.name).resolve()
        self.layer = AgenticLayer.initialize(base / 'tree', base / 'state')
        self.layer.authoring.import_package(
            {'actor_id': 'tests', 'actor_kind': 'host', 'reason': 'workflow run tests'}, 'run-flows',
            {'files': [{'path': 'agentic.yaml', 'content': MANIFEST}, {'path': 'instructions/note.md', 'content': 'A note.\n'},
                       *({'path': path, 'content': text} for path, text in STEPS.items())]})
        self.runtime.agentic_layer = self.layer
        # The same driver as the Learning Applier's runs: an agent has one running run across both.
        self.workflows = WorkflowRuns(self.runtime, clock=lambda: self.now, monotonic=lambda: self.tick, driver=self.runs.driver,
                                      zone='UTC')
        self.schedule_engine = ScheduleEngine(self.runtime, clock=lambda: self.now)
        self.operations = WorkflowRunOperations(self.runtime, clock=lambda: self.now, runs=self.workflows).register()
        # A session's run reports through the sessions service; its conversation is the fake chat's (see test_sessions_core).
        self.root = base
        self.runtime.paths = InstancePaths(base / 'instance', {})
        self.runtime.paths.operations.mkdir(parents=True, exist_ok=True)
        (self.runtime.paths.operations / 'agents').mkdir(exist_ok=True)
        # The same opener serves the Learning Applier's runs (replace) and a session's conversation (open).
        self.chat = chat = FakeChat()
        opener, applier_handle = self.opener, self.opener.handle
        opener.open, opener.turn_on, opener.turn_off, opener.forget = chat.open, chat.opener.turn_on, chat.opener.turn_off, chat.opener.forget
        opener.busy = chat.opener.busy
        opener.managed = NS(snapshot=chat.managed.snapshot, close=chat.managed.close, forget=chat.managed.forget,
                            handle=lambda agent: chat.managed.handle(agent) or applier_handle(agent))
        self.runtime.native_chat.arbiter, self.runtime.native_chat.locks = chat.arbiter, chat.locks
        self.sessions = Sessions(self.runtime, clock=lambda: self.now, monotonic=lambda: self.tick,
                                 spawn=lambda target, *args: target(*args), sleep=lambda seconds: setattr(self, 'tick', self.tick + seconds),
                                 step_seconds=0).register()
        self.manager = self.runtime.coordinator
        known = {ctx.principal_id: ctx for ctx in (self.runtime.owner, self.runtime.coordinator, self.runtime.worker, self.applier)}
        previous = self.runtime.application.policy.context_for

        def context_for(agent, **kwargs):
            if agent not in known:
                known[agent] = InvocationContext(Principal(agent, 'agent'), source='mcp', profile_revision=1,
                                                 global_capabilities={'read_global_context'})
            return known[agent]
        self.runtime.application.policy.context_for = context_for
        for target, replacement in (('qorqut.native_chat.store.active_profile', lambda conn, agent, *a, **k: {'agent_id': agent}),
                                    ('qorqut.managed_runtime.options.write', lambda *a, **k: None)):
            patcher = patch(target, replacement)
            patcher.start()
            self.addCleanup(patcher.stop)
        # A run is requested only for the Learning Applier, so it is the agent of these runs; the permanent workers (the host's
        # worker and a second one) are the agents that can no longer be given one. A session's run is in test_session_workflows.
        self.owner_ctx, self.lead_ctx, self.worker_ctx = self.runtime.owner, self.runtime.coordinator, self.applier
        self.worker = self.applier.principal_id
        self.permanent = self.runtime.worker
        self.other = self.second_worker()

    def second_worker(self):
        """A session: the other agent a run may belong to. Its profile has the role ``session`` and it has a ``sessions`` row, as
        ``Sessions.start`` makes them; its run is made by ``session_run`` (a request is for the Learning Applier alone)."""
        identity = new_id()
        with self.runtime.database.transaction() as uow:
            uow.repository('principals').insert({'id': identity, 'kind': 'agent', 'display_name': 'Second session'})
            uow.repository('agent_profiles', project_id=None).insert({
                'agent_id': identity, 'principal_id': identity, 'name': 'second-session', 'workspace': '/second-session',
                'status': 'active', 'profile_json': {'name': 'second-session', 'status': 'active', 'role': {'id': 'session'},
                                                     'runtime': 'claude-code',
                                                     'scope': {'kind': 'ecosystem', 'global_capabilities': ['read_global_context']}}})
            uow.connection.execute(
                "INSERT INTO sessions(id,type,title,manager_id,state,task_ids_json,arguments_json,toolkits_json,client,model,folder,"
                "created_at) VALUES(?,'general','Second session',?,'running','[]','{}','[]','claude','sonnet',?,'2026-11-22T03:00:00Z')",
                (identity, self.lead, f'agents/general/sessions/{identity}'))
        return InvocationContext(Principal(identity, 'agent'), source='mcp', profile_revision=1, global_capabilities={'read_global_context'})

    def session_run(self, workflow=PLAIN_REF, agent=None, *, running=True, **more):
        """The run of a session, as ``Sessions.compose`` makes it with the session (queued, no engine run), its engine run started
        by the outside pass, and, once the session's conversation is open, running."""
        identity = new_id()
        agent = agent or self.other.principal_id
        with self.runtime.database.transaction() as uow:
            uow.repository('workflow_runs').insert({
                'id': identity, 'workflow_ref': workflow, 'description': '', 'agent_id': agent, 'session': 'fresh', 'state': 'queued',
                'requested_by': self.lead, 'requested_kind': 'coordinator', 'schedule_id': None,
                'arguments_json': more.get('arguments') or {}, 'engine_run_id': None, 'engine_settled_at': None,
                'conversation_id': None, 'attempts': 0, 'queued_at': '2026-11-22T03:00:30.000000Z', 'started_at': None,
                'seen_at': None, 'finished_at': None, 'closed_at': None, 'result_json': None})
        self.step()
        if running:
            with self.runtime.database.transaction() as uow:
                uow.connection.execute("UPDATE workflow_runs SET state='running',attempts=1,started_at=queued_at WHERE id=?", (identity,))
        return run_view(self.record(identity))

    # ----- passes --------------------------------------------------------------------------------------------------------

    def due(self):
        with self.runtime.database.transaction() as uow:
            produced = [ref['workflow_run_id'] for ref in self.schedule_engine.pass_in_uow(uow) if 'workflow_run_id' in ref]
            return produced + self.workflows.due(uow, force=True)

    def step(self, seconds=30):
        """One look of the backend at the engine runs of the queue, later."""
        self.tick += seconds
        self.workflows.step()

    # ----- calls ---------------------------------------------------------------------------------------------------------

    def request(self, workflow=PLAIN_REF, agent=None, *, ctx=None, **more):
        agent = agent or self.worker_ctx.principal_id
        if agent == self.other.principal_id:
            return self.session_run(workflow, agent, running=False, **more)
        return self.ok('workflow_run_request', {'workflow': workflow, 'agent_id': agent, **more}, ctx=ctx or self.owner_ctx)['run']

    def record(self, identity):
        with self.runtime.database.read() as uow:
            return uow.repository('workflow_runs').get(identity)

    def session_row(self, identity):
        with self.runtime.database.read() as uow:
            return session_store.get(uow.connection, identity)

    def ctx_of(self, identity):
        return self.runtime.application.policy.context_for(identity)

    def tickle(self, count=1):
        for _ in range(count):
            self.tick += 10
            self.workflows.step()
            self.sessions.step()

    def schedule(self, identity):
        with self.runtime.database.read() as uow:
            return uow.repository('schedules', project_id=None).get(identity)

    def runs_of(self, **where):
        clause = ' AND '.join(f'{name}=?' for name in where) or '1=1'
        with self.runtime.database.read() as uow:
            return [uow.repository('workflow_runs').get(row['id']) for row in uow.connection.execute(
                f'SELECT id FROM workflow_runs WHERE {clause} ORDER BY queued_at, id', tuple(where.values()))]

    def engine(self, run):
        return self.layer.workflows.get(self.record(run)['engine_run_id'])['run']

    def complete(self, run, *steps, output=None):
        """Finish steps of the run's engine run as its agent would."""
        found = self.record(run)
        actor = {'actor_id': found['agent_id'], 'actor_kind': 'agent'}
        for number, step in enumerate(steps):
            self.layer.workflows.complete_step(found['engine_run_id'], step, actor, f'{step}-{number}', 'Done.', output)

    def events(self, kind=None):
        """Every inbox event of workflow runs, oldest first: ``(type, summary, [(agent, required)])``."""
        with self.runtime.database.read() as uow:
            rows = uow.connection.execute("SELECT id,event_type,summary FROM inbox_events WHERE source_type='workflow_runs' "
                                          'AND event_type=COALESCE(?,event_type) ORDER BY id', (kind,)).fetchall()
            return [(row['event_type'], row['summary'], sorted(tuple(delivery) for delivery in uow.connection.execute(
                'SELECT agent_id,required FROM inbox_deliveries WHERE event_id=?', (row['id'],)))) for row in rows]

    def give_task(self, agent_id, status='working'):
        identity = new_id()
        with self.runtime.database.transaction() as uow:
            uow.connection.execute("INSERT INTO tasks(project_id,id,title,status,created_by,created_at,updated_at,worker_ids_json) "
                                   "VALUES(NULL,?,'A Task',?,?,'2026-11-01T09:00:00.000000Z','2026-11-01T09:00:00.000000Z',?)",
                                   (identity, status, self.owner_ctx.principal_id, json.dumps([agent_id])))
        return identity

    def end_task(self, identity):
        with self.runtime.database.transaction() as uow:
            uow.connection.execute("UPDATE tasks SET status='done' WHERE id=?", (identity,))

    def started(self, workflow=PLAIN_REF, agent=None, **more):
        """A run asked for and started: in the agent's current conversation, or in a fresh one."""
        run = self.request(workflow, agent, **more)
        if agent == self.other.principal_id:
            self.step()
            with self.runtime.database.transaction() as uow:
                uow.connection.execute("UPDATE workflow_runs SET state='running',attempts=1,started_at=queued_at WHERE id=?", (run['id'],))
        elif run['session'] == 'current':
            self.due()
        else:
            self.pass_()
            self.pass_()
        self.assertEqual(self.record(run['id'])['state'], 'running')
        return run['id']


class RequestTests(RunCase):
    def test_the_owner_and_ordubashy_ask_for_a_run_and_it_is_queued_with_its_engine_run_started(self):
        by_owner = self.request()
        by_lead = self.request(PLAIN_REF, ctx=self.lead_ctx)
        self.assertEqual((by_owner['requested_kind'], by_owner['requested_by'], by_owner['state'], by_owner['session']),
                         ('owner', self.owner, 'queued', 'current'))
        self.assertEqual((by_lead['requested_kind'], by_lead['requested_by'], by_lead['agent_id']),
                         ('coordinator', self.lead, self.worker))
        row = self.record(by_owner['id'])
        self.assertEqual((row['description'], row['workflow_ref'], row['attempts']), ("Two steps in the agent's own conversation.", PLAIN_REF, 0))
        engine = self.engine(by_owner['id'])
        # The engine run belongs to the host and its operation is the run's id.
        self.assertEqual((engine['state'], engine['actor'], [step['state'] for step in engine['steps']]),
                         ('running', HOST_ACTOR, ['pending', 'pending']))
        self.assertEqual(engine['events'][0]['payload']['operation_id'], by_owner['id'])

    def test_a_repeated_request_with_the_same_key_finds_the_run_it_made(self):
        arguments = {'workflow': PLAIN_REF, 'agent_id': self.worker, 'scope': 'global'}
        options = {'idempotency_key': 'same-key'}
        first = self.runtime.application.invoke(self.owner_ctx, 'workflow_run_request', arguments, options)
        again = self.runtime.application.invoke(self.owner_ctx, 'workflow_run_request', arguments, options)
        self.assertEqual((first.status, again.status), ('ok', 'ok'))
        self.assertEqual(first.data['run']['id'], again.data['run']['id'])
        self.assertEqual(len(self.runs_of()), 1)
        self.assertEqual(self.layer.workflows.list()['total'], 1)

    def test_a_worker_cannot_ask_for_a_run(self):
        self.refused('workflow_run_request', {'workflow': PLAIN_REF, 'agent_id': self.worker}, ctx=self.worker_ctx, code='forbidden')
        self.refused('workflow_run_request', {'workflow': PLAIN_REF, 'agent_id': self.worker}, ctx=self.applier, code='forbidden')
        self.assertEqual(self.runs_of(), [])

    def test_a_run_is_requested_for_the_learning_applier_alone_every_other_run_is_a_session(self):
        self.refused('workflow_run_request', {'workflow': PLAIN_REF, 'agent_id': self.lead}, ctx=self.owner_ctx,
                     says='A workflow run is a session')
        self.refused('workflow_run_request', {'workflow': PLAIN_REF, 'agent_id': self.permanent.principal_id}, ctx=self.lead_ctx,
                     says='sessions_start')
        self.refused('workflow_run_request', {'workflow': PLAIN_REF, 'agent_id': self.owner}, ctx=self.owner_ctx,
                     says='Learning Applier')
        self.assertEqual(self.request(PLAIN_REF, self.applier.principal_id)['agent_id'], self.applier.principal_id)
        self.assertEqual(len(self.runs_of()), 1)

    def test_what_may_work_a_run_is_a_session_or_the_learning_applier_and_never_ordubashy(self):
        with self.runtime.database.read() as uow:
            connection = uow.connection
            self.assertIsNone(access.refusal(connection, self.worker))
            self.assertIn('Ordubashy cannot be given', access.refusal(connection, self.lead))
            self.assertIsNone(access.refusal(connection, self.other.principal_id))

    def test_an_unknown_workflow_and_one_that_is_not_a_workflow_are_refused_before_any_engine_run(self):
        self.refused('workflow_run_request', {'workflow': 'run-flows/missing', 'agent_id': self.worker}, ctx=self.owner_ctx,
                     code='not_found', says='There is no saved workflow run-flows/missing')
        self.refused('workflow_run_request', {'workflow': 'nowhere/plain', 'agent_id': self.worker}, ctx=self.owner_ctx,
                     code='not_found')
        self.assertEqual((self.runs_of(), self.layer.workflows.list()['total']), ([], 0))

    def test_an_entry_that_is_not_a_workflow_is_refused(self):
        self.refused('workflow_run_request', {'workflow': 'run-flows/note', 'agent_id': self.worker}, ctx=self.owner_ctx,
                     says='run-flows/note is not a workflow')
        self.assertEqual((self.runs_of(), self.layer.workflows.list()['total']), ([], 0))

    def test_the_workflow_must_be_available_under_the_selection_the_host_gives_the_agent(self):
        chosen = {'package_ids': ['somewhere-else'], 'project_id': None, 'work_type': None}
        asked = []
        self.runtime.agentic_view = NS(selection=lambda profile: asked.append(profile) or chosen)
        self.runtime.resolver = NS(profile=lambda principal: (('profile', principal.id), {}))
        refused = self.refused('workflow_run_request', {'workflow': PLAIN_REF, 'agent_id': self.worker}, ctx=self.owner_ctx,
                               says='not available to this agent')
        self.assertEqual((refused['code'], asked), ('validation_error', [('profile', self.worker)]))
        self.assertEqual((self.runs_of(), self.layer.workflows.list()['total']), ([], 0))
        chosen['package_ids'] = ['run-flows']
        run = self.request()
        # The engine run keeps the selection it was started with, for the steps that follow.
        self.assertEqual(self.engine(run['id'])['selection'], chosen)

    def test_a_workflow_that_needs_arguments_before_it_starts_is_refused_naming_them_and_its_engine_run_is_cancelled(self):
        refused = self.refused('workflow_run_request', {'workflow': TOPIC_REF, 'agent_id': self.worker}, ctx=self.owner_ctx,
                               says='topic (What is the topic?)')
        self.assertEqual(refused['code'], 'validation_error')
        engine, = self.layer.workflows.list()['runs']
        self.assertEqual((engine['state'], self.runs_of()), ('cancelled', []))
        # Given the argument, the same workflow is asked for, and the engine records where it came from.
        run = self.request(TOPIC_REF, arguments={'topic': 'cats'})
        argument = self.engine(run['id'])['arguments']['topic']
        self.assertEqual((argument['value'], argument['source'], run['arguments']), ('cats', 'run request', {'topic': 'cats'}))
        self.refused('workflow_run_request', {'workflow': TOPIC_REF, 'agent_id': self.worker, 'arguments': {'topic': 5}},
                     ctx=self.owner_ctx, says='topic')

    def test_the_session_is_the_workflows_own_unless_the_request_names_one(self):
        self.assertEqual([self.request(ref)['session'] for ref in (PLAIN_REF, FRESH_REF, BARE_REF)], ['current', 'fresh', 'fresh'])
        self.assertEqual(self.request(PLAIN_REF, session='fresh')['session'], 'fresh')
        self.assertEqual(self.request(FRESH_REF, session='current')['session'], 'current')


class ReadingTests(RunCase):
    def test_the_agent_reads_its_running_run_else_its_oldest_waiting_one_and_requesters_name_a_run(self):
        self.assertEqual(self.ok('workflow_run_get', ctx=self.worker_ctx), {'run': None})
        first, second = self.request(), self.request()
        self.assertEqual(self.ok('workflow_run_get', ctx=self.worker_ctx)['run']['id'], first['id'])
        self.due()
        shown = self.ok('workflow_run_get', ctx=self.worker_ctx)
        self.assertEqual((shown['run']['id'], shown['run']['state']), (first['id'], 'running'))
        self.assertEqual(shown['workflow']['description'], "Two steps in the agent's own conversation.")
        # The steps as the step operations answer them: the first unfinished step is the one in hand.
        self.assertEqual(shown['steps'], [{'id': 'first', 'text': 'Do the first thing.', 'state': 'pending', 'current': True},
                                          {'id': 'second', 'text': 'Do the second thing.', 'state': 'pending'}])
        self.assertEqual((shown['next_step'], shown['finished']), ({'id': 'first', 'text': 'Do the first thing.'}, False))
        by_id = self.ok('workflow_run_get', {'run_id': second['id']}, ctx=self.lead_ctx)
        self.assertEqual((by_id['run']['id'], by_id['run']['state']), (second['id'], 'queued'))
        self.assertEqual(self.ok('workflow_run_get', {'run_id': second['id']}, ctx=self.owner_ctx)['run']['id'], second['id'])
        self.refused('workflow_run_get', ctx=self.lead_ctx, says='Name the run')
        self.refused('workflow_run_get', {'run_id': first['id']}, ctx=self.other, code='forbidden')
        self.refused('workflow_run_get', {'run_id': 'no-such-run'}, ctx=self.owner_ctx, code='not_found')

    def test_a_fresh_run_shows_the_text_the_workflow_adds_and_a_run_with_output_its_schema(self):
        added = self.request(FRESH_REF)
        self.assertEqual(self.ok('workflow_run_get', {'run_id': added['id']}, ctx=self.owner_ctx)['workflow']['add'], 'Keep the tone friendly.')
        counted = self.request(OUTPUT_REF)
        schema = self.ok('workflow_run_get', {'run_id': counted['id']}, ctx=self.owner_ctx)['workflow']['output_schema']
        self.assertEqual(schema['required'], ['count'])

    def test_the_list_is_for_requesters_newest_first_and_can_be_narrowed(self):
        first = self.request()
        self.now += timedelta(minutes=1)
        second = self.request()
        shown = self.ok('workflow_runs_list', ctx=self.lead_ctx)
        self.assertEqual(([run['id'] for run in shown['runs']], shown['counts']['queued'], shown['counts']['done']),
                         ([second['id'], first['id']], 2, 0))
        self.assertEqual([run['id'] for run in self.ok('workflow_runs_list', {'agent_id': self.worker}, ctx=self.owner_ctx)['runs']],
                         [second['id'], first['id']])
        self.assertEqual(self.ok('workflow_runs_list', {'agent_id': self.lead}, ctx=self.owner_ctx)['runs'], [])
        self.assertEqual(self.ok('workflow_runs_list', {'state': 'done'}, ctx=self.owner_ctx)['runs'], [])
        self.refused('workflow_runs_list', ctx=self.worker_ctx, code='forbidden')

    def test_list_filters_workflow_query_limits_and_workflow_start_id(self):
        result = self.ok('sessions_start', {'title': 'TIDE Research', 'brief': 'Prepare a special page',
                                            'workflow': PLAIN_REF}, ctx=self.manager)
        session = result['session']
        self.assertEqual(result['run_id'], session['id'])
        with self.runtime.database.transaction() as uow:
            repo = uow.repository('workflow_runs')
            original = repo.get(session['id'])
            repo.update(session['id'], {'arguments_json': {'research_folder': '/research/TIDE'},
                                        'result_json': {'output': {'pr': 'https://example.com/pr'}}})
            for number in range(51):
                repo.insert({**original, 'id': f'copy-{number:02}', 'workflow_ref': FRESH_REF,
                             'arguments_json': {'brief': 'Common subject'},
                             'queued_at': f'2026-11-22T04:{number:02}:00Z'})
        def listed(**args):
            return self.ok('workflow_runs_list', args, ctx=self.owner_ctx)
        self.assertEqual(len(listed()['runs']), 50)
        statements = []
        with self.runtime.database.read() as uow:
            uow.connection.set_trace_callback(statements.append)
            try:
                self.operations.runs_list(self.owner_ctx, {'workflow': FRESH_REF, 'cursor': '5'}, None, uow)
            finally:
                uow.connection.set_trace_callback(None)
        self.assertTrue(any('ORDER BY queued_at DESC, rowid DESC LIMIT 6 OFFSET 5' in sql for sql in statements))
        self.assertEqual(len(listed(workflow=FRESH_REF)['runs']), 5)
        self.assertEqual(len(listed(query='COMMON')['runs']), 5)
        self.assertEqual(len(listed(query='COMMON', limit=7)['runs']), 7)
        self.assertEqual(listed(query='COMMON')['next_cursor'], '5')
        self.assertEqual(len(listed(workflow=FRESH_REF, limit=7)['runs']), 7)
        self.assertEqual(len(listed(workflow=FRESH_REF, cursor='5')['runs']), 5)
        for query in ('tide', 'SPECIAL', '/RESEARCH/tide'):
            found = listed(workflow=PLAIN_REF, query=query)['runs']
            self.assertEqual([run['id'] for run in found], [session['id']])
            self.assertEqual(found[0]['research_folder'], '/research/TIDE')
            self.assertEqual(found[0]['output'], {'pr': 'https://example.com/pr'})
        self.assertEqual(listed(workflow=FRESH_REF, query='tide')['runs'], [])
        self.assertEqual(len(listed(query='research')['runs']), 1)
        self.assertNotIn('run_id', self.ok('sessions_start', {'title': 'Other', 'brief': 'Do it'}, ctx=self.manager))


class CurrentSessionTests(RunCase):
    def test_a_current_run_becomes_running_on_the_pass_and_its_agent_gets_one_required_event(self):
        run = self.request()
        self.assertEqual(self.events(), [])
        self.assertEqual(self.due(), [run['id']])
        row = self.record(run['id'])
        self.assertEqual((row['state'], row['conversation_id'], row['attempts'], row['started_at']),
                         ('running', None, 1, '2026-11-22T03:00:30.000000Z'))
        (kind, summary, delivered), = self.events()
        self.assertEqual((kind, delivered), ('workflow_run_assigned', [(self.worker, 1)]))
        self.assertIn(run['id'], summary)
        self.assertIn("Two steps in the agent's own conversation.", summary)
        self.assertIn('workflow_run_get', summary)
        # No conversation is closed or opened, and nothing is told twice.
        self.assertEqual(self.opener.opened, [])
        self.assertEqual(self.due(), [])
        self.assertEqual(len(self.events()), 1)

    def test_an_agent_has_one_running_run_and_the_next_waits_until_it_ends(self):
        first, second = self.request(), self.request()
        self.assertEqual(self.due(), [first['id']])
        self.assertEqual((self.record(first['id'])['state'], self.record(second['id'])['state']), ('running', 'queued'))
        self.complete(first['id'], 'first', 'second')
        self.ok('workflow_run_finish', {'run_id': first['id'], 'summary': 'Done.'}, ctx=self.worker_ctx)
        self.assertEqual(self.due(), [second['id']])
        told = [delivered[0][0] for _, _, delivered in self.events('workflow_run_assigned')]
        self.assertEqual(told, [self.worker, self.worker])

    def test_the_reconcile_pass_is_paced_to_once_a_minute_and_a_run_waits_for_its_engine_run(self):
        run = self.request()
        with self.runtime.database.transaction() as uow:
            self.assertEqual(self.workflows.due(uow), [run['id']])
        with self.runtime.database.transaction() as uow:
            self.assertEqual(self.workflows.due(uow), [])          # paced: the last look was a moment ago
        self.tick += 61
        with self.runtime.database.transaction() as uow:
            self.assertEqual(self.workflows.due(uow), [])          # the agent has a running run: the next waits
        # A run with no engine run is not given to anybody.
        waiting = self.request()
        with self.runtime.database.transaction() as uow:
            uow.connection.execute("UPDATE workflow_runs SET engine_run_id=NULL WHERE id=?", (waiting['id'],))
        self.complete(run['id'], 'first', 'second')
        self.ok('workflow_run_finish', {'run_id': run['id'], 'summary': 'Done.'}, ctx=self.worker_ctx)
        self.assertEqual(self.due(), [])
        self.assertEqual(self.record(waiting['id'])['state'], 'queued')


class FreshSessionTests(RunCase):
    def test_a_fresh_run_starts_in_a_new_conversation_with_its_kickoff_and_with_the_run_s_added_text(self):
        run = self.request(FRESH_REF)
        self.opener.conversation, self.opener.phase = 'yesterday', 'idle'
        self.pass_()
        opened, = self.opener.opened
        self.assertEqual((opened['closing'], opened['key']), ('yesterday', f'workflow:{run["id"]}:1'))
        self.assertEqual(opened['text'], '\n'.join([
            '<qorqut-workflow>', 'Workflow run: One step in a fresh conversation with added text.', f'Run: {run["id"]}',
            f'Workflow: {FRESH_REF}', 'Requested by: the owner', 'Keep the tone friendly.',
            'This is a fresh conversation started for this run alone. Call workflow_run_get to read the run and its first step. '
            'Work the steps in order and mark each with workflow_step_done. When every step is finished, call '
            'workflow_run_finish with a summary and the output. Nobody is waiting for a reply in this chat.',
            '</qorqut-workflow>']))
        self.pass_()
        row = self.record(run['id'])
        self.assertEqual((row['state'], row['conversation_id'], row['attempts']), ('running', 'conversation-1', 1))
        # A fresh run is not given an inbox event: its first message is the kickoff.
        self.assertEqual(self.events(), [])

    def test_a_workflow_without_added_text_and_other_requesters_are_named_in_the_kickoff(self):
        by_lead = self.request(BARE_REF, ctx=self.lead_ctx)
        self.pass_()
        text = self.opener.opened[0]['text'].splitlines()
        self.assertEqual(text[:5], ['<qorqut-workflow>', 'Workflow run: One step in a fresh conversation.', f'Run: {by_lead["id"]}',
                                    f'Workflow: {BARE_REF}', 'Requested by: Ordubashy'])
        self.assertTrue(text[5].startswith('This is a fresh conversation started for this run alone.'))
        self.assertEqual(len(text), 7)
        self.assertNotIn(STARTED_BEFORE, text)

    def test_a_task_in_progress_no_longer_holds_a_fresh_run_back(self):
        run = self.request(FRESH_REF)
        self.give_task(self.worker)
        self.pass_(); self.pass_()
        self.assertEqual((len(self.opener.opened), self.record(run['id'])['state']), (1, 'running'))

    def test_a_fresh_run_waits_for_a_running_run_of_either_session(self):
        current = self.started(PLAIN_REF)
        fresh = self.request(FRESH_REF)
        self.pass_(); self.pass_()
        self.assertEqual((self.opener.opened, self.record(fresh['id'])['state']), ([], 'queued'))
        self.complete(current, 'first', 'second')
        self.ok('workflow_run_finish', {'run_id': current, 'summary': 'Done.'}, ctx=self.worker_ctx)
        self.pass_(); self.pass_()
        self.assertEqual(self.record(fresh['id'])['state'], 'running')

    def test_the_learning_applier_has_no_tasks_and_one_running_run_across_both_kinds_of_run(self):
        applier = self.applier.principal_id
        extraction = self.start('extraction')                        # the Applier's own scheduled run, on the same driver
        run = self.request(FRESH_REF, applier)
        self.pass_(); self.pass_()
        self.assertEqual((self.record(run['id'])['state'], self.row(extraction)['state']), ('queued', 'running'))
        self.assertEqual(self.ok('experience_run_finish', {'run_id': extraction, 'summary': 'Done.'})['run']['state'], 'done')
        self.pass_(); self.pass_()
        self.assertEqual(self.record(run['id'])['state'], 'running')

    def test_a_conversation_that_was_lost_is_started_once_more_with_a_line_saying_so_and_then_given_up(self):
        run = self.started(FRESH_REF)
        self.opener.conversation = None                              # the session ended without workflow_run_finish
        self.now += timedelta(minutes=5)
        self.pass_()
        self.assertEqual(self.record(run)['state'], 'running')
        self.now += timedelta(minutes=20)
        self.pass_()
        self.assertEqual((self.record(run)['state'], self.record(run)['conversation_id']), ('queued', None))
        self.pass_(); self.pass_()
        row = self.record(run)
        self.assertEqual((row['state'], row['attempts'], row['conversation_id']), ('running', 2, 'conversation-2'))
        second = self.opener.opened[1]
        self.assertEqual(second['key'], f'workflow:{run}:2')
        self.assertEqual(second['text'].splitlines()[-2], STARTED_BEFORE)
        self.opener.conversation = 'something-else'
        self.now += timedelta(minutes=21)
        self.pass_()
        row = self.record(run)
        self.assertEqual((row['state'], row['result_json']), ('abandoned', {'reason': 'The conversation ended before the run was finished',
                                                                          'code': 'conversation_ended'}))
        # Its engine run is cancelled by the outside pass, once.
        self.assertEqual((self.engine(run)['state'], self.record(run)['engine_settled_at']), ('running', None))
        self.step()
        self.assertEqual((self.engine(run)['state'], self.record(run)['engine_settled_at'] is not None), ('cancelled', True))
        self.refused('workflow_run_finish', {'run_id': run, 'summary': 'Late.'}, ctx=self.worker_ctx, code='invalid_transition')

    def test_a_start_that_cannot_open_a_conversation_is_given_up_after_three_and_its_engine_run_cancelled(self):
        run = self.request(FRESH_REF)
        self.opener.fail = 'close_timeout'
        for _ in range(6):
            self.pass_(130)                                           # each start, then the record of how it ended, after the pause
        row = self.record(run['id'])
        self.assertEqual((row['state'], row['attempts'], row['result_json']['code']), ('abandoned', 3, 'close_timeout'))
        self.step()
        self.assertEqual(self.engine(run['id'])['state'], 'cancelled')


class FinishTests(RunCase):
    def test_a_run_is_finished_only_when_every_step_is_and_the_answer_names_the_ones_that_are_not(self):
        run = self.started()
        refused = self.refused('workflow_run_finish', {'run_id': run, 'summary': 'Done.'}, ctx=self.worker_ctx,
                               says='These steps are not finished: first, second')
        self.assertEqual(refused['code'], 'validation_error')
        self.complete(run, 'first')
        self.refused('workflow_run_finish', {'run_id': run, 'summary': 'Done.'}, ctx=self.worker_ctx, says='second')
        self.assertEqual((self.record(run)['state'], self.events('workflow_run_finished')), ('running', []))

    def test_an_output_that_does_not_match_the_workflow_s_schema_is_refused_with_the_reason_and_a_good_one_is_recorded(self):
        run = self.started(OUTPUT_REF)
        self.complete(run, 'count')
        for output in ({'count': 'many'}, {}, None, {'count': 3, 'more': 1}):
            refused = self.refused('workflow_run_finish', {'run_id': run, 'summary': 'Counted.', **({} if output is None else {'output': output})},
                                   ctx=self.worker_ctx, says='does not match the workflow')
            self.assertEqual(refused['code'], 'validation_error')
        self.assertEqual(self.record(run)['state'], 'running')
        done = self.ok('workflow_run_finish', {'run_id': run, 'summary': 'Counted three.', 'output': {'count': 3}}, ctx=self.worker_ctx)['run']
        self.assertEqual((done['state'], done['result']), ('done', {'summary': 'Counted three.', 'output': {'count': 3}}))
        engine = self.engine(run)
        self.assertEqual((engine['state'], engine['output'], engine['output_summary']), ('completed', {'count': 3}, 'Counted three.'))
        # Its engine run needs nothing more.
        self.assertIsNotNone(self.record(run)['engine_settled_at'])

    def test_a_finish_that_ended_before_it_was_stored_can_be_said_again_in_other_words(self):
        run = self.started(OUTPUT_REF)
        self.complete(run, 'count')
        # Stand-in: the engine has recorded the output, and the write that ends the run is refused.
        with patch.object(self.operations, 'take', side_effect=DomainError('maintenance', 'Writes are closed', retryable=True)):
            self.refused('workflow_run_finish', {'run_id': run, 'summary': 'Counted three.', 'output': {'count': 3}},
                         ctx=self.worker_ctx, code='maintenance')
        self.assertEqual(self.record(run)['state'], 'running')
        self.refused('workflow_run_finish', {'run_id': run, 'summary': 'Counted four.', 'output': {'count': 4}},
                     ctx=self.worker_ctx, says='Finish it with that output: {"count": 3}')
        done = self.ok('workflow_run_finish', {'run_id': run, 'summary': 'I counted three.', 'output': {'count': 3}},
                       ctx=self.worker_ctx)['run']
        self.assertEqual((done['state'], done['result']['output']), ('done', {'count': 3}))
        self.assertEqual(len(self.events('workflow_run_finished')), 1)

    def test_the_coordinator_is_told_once_with_the_workflow_the_agent_and_the_summary_cut_to_the_limit(self):
        run = self.started()
        self.complete(run, 'first', 'second')
        summary = 'Wrote the pieces. ' * 200
        self.ok('workflow_run_finish', {'run_id': run, 'summary': summary}, ctx=self.worker_ctx)
        (kind, text, delivered), = self.events('workflow_run_finished')
        self.assertEqual((kind, delivered), ('workflow_run_finished', [(self.lead, 1)]))
        self.assertTrue(text.startswith(f'Workflow run finished: {PLAIN_REF} by Overseer. Wrote the pieces.'))
        self.assertLessEqual(len(text), 500)
        self.assertEqual(len(summary) > 500, True)
        # Finishing again finds nothing running, and nothing is told twice.
        self.refused('workflow_run_finish', {'run_id': run, 'summary': 'Again.'}, ctx=self.worker_ctx, code='invalid_transition')
        self.assertEqual(len(self.events('workflow_run_finished')), 1)

    def test_only_the_runs_own_agent_finishes_it(self):
        run = self.started()
        self.complete(run, 'first', 'second')
        for ctx in (self.other, self.permanent):
            self.refused('workflow_run_finish', {'run_id': run, 'summary': 'Done.'}, ctx=ctx, code='forbidden')
        # Ordubashy is allowed the tool by policy (a worker he creates holds it); the handler tells him in plain words that the run
        # is not his to finish and what he may do with it. The owner's dashboard is not offered the tool at all.
        error = self.refused('workflow_run_finish', {'run_id': run, 'summary': 'Done.'}, ctx=self.lead_ctx, code='forbidden',
                             says='Only the agent a workflow run was given to finishes it')
        self.assertIn('workflow_run_get', error['message'])
        self.assertIn('workflow_run_cancel', error['message'])
        self.refused('workflow_run_finish', {'run_id': run, 'summary': 'Done.'}, ctx=self.owner_ctx, code='forbidden',
                     says='not exposed')
        self.refused('workflow_run_finish', {'run_id': 'none', 'summary': 'Done.'}, ctx=self.worker_ctx, code='not_found')
        self.assertEqual(self.record(run)['state'], 'running')

    def test_a_run_that_is_not_running_is_not_finished(self):
        run = self.request()
        self.refused('workflow_run_finish', {'run_id': run['id'], 'summary': 'Done.'}, ctx=self.worker_ctx, code='invalid_transition')


class AfterFinishTests(RunCase):
    def finished_fresh(self):
        run = self.started(FRESH_REF)
        self.complete(run, 'only')
        self.ok('workflow_run_finish', {'run_id': run, 'summary': 'Done.'}, ctx=self.worker_ctx)
        return run

    def test_the_conversation_of_a_finished_fresh_run_is_replaced_once_with_the_fixed_line_when_the_agent_is_idle(self):
        run = self.finished_fresh()
        opened = len(self.opener.opened)
        self.opener.phase = 'working'
        self.pass_()
        self.assertEqual((len(self.opener.opened), self.record(run)['closed_at']), (opened, None))
        self.opener.phase = 'idle'
        self.pass_()
        replaced = self.opener.opened[-1]
        self.assertEqual((replaced['closing'], replaced['text'], replaced['key']), ('conversation-1', TAKE_UP_WORK, f'workflow-close:{run}'))
        self.pass_()
        self.assertIsNotNone(self.record(run)['closed_at'])
        for _ in range(3):
            self.pass_()
        self.assertEqual(len(self.opener.opened), opened + 1)

    def test_a_task_in_progress_no_longer_holds_the_replacement_back(self):
        run = self.finished_fresh()
        opened = len(self.opener.opened)
        self.give_task(self.worker)
        self.pass_(); self.pass_()
        self.assertEqual((len(self.opener.opened), self.record(run)['closed_at'] is not None), (opened + 1, True))

    def test_a_current_run_and_a_conversation_that_is_gone_ask_for_no_replacement(self):
        current = self.started(PLAIN_REF)
        self.complete(current, 'first', 'second')
        self.ok('workflow_run_finish', {'run_id': current, 'summary': 'Done.'}, ctx=self.worker_ctx)
        for _ in range(3):
            self.pass_()
        self.assertEqual(self.opener.opened, [])
        run = self.finished_fresh()
        opened = len(self.opener.opened)
        self.opener.conversation = 'another-one'                       # the run's own conversation is not the one that runs now
        self.pass_()
        self.assertEqual((len(self.opener.opened), self.record(run)['closed_at'] is not None), (opened, True))

    def test_a_cancelled_fresh_run_is_closed_the_same_way_but_a_waiting_run_that_can_start_goes_first(self):
        run = self.started(FRESH_REF)
        self.ok('workflow_run_cancel', {'run_id': run}, ctx=self.owner_ctx)
        waiting = self.request(BARE_REF)
        opened = len(self.opener.opened)
        self.pass_(); self.pass_()
        # The waiting run starts, which replaces the conversation anyway; nothing is asked about the cancelled run meanwhile.
        self.assertEqual((self.record(waiting['id'])['state'], len(self.opener.opened), self.record(run)['closed_at']),
                         ('running', opened + 1, None))
        self.complete(waiting['id'], 'only')
        self.ok('workflow_run_finish', {'run_id': waiting['id'], 'summary': 'Done.'}, ctx=self.worker_ctx)
        for _ in range(4):
            self.pass_()
        # The cancelled run's conversation is no longer the one that runs, so that is only recorded; the finished run's is replaced.
        self.assertEqual((len(self.opener.opened), self.opener.opened[-1]['text'], self.opener.opened[-1]['key']),
                         (opened + 2, TAKE_UP_WORK, f'workflow-close:{waiting["id"]}'))
        self.assertEqual([self.record(item)['closed_at'] is not None for item in (run, waiting['id'])], [True, True])


class CancelTests(RunCase):
    def test_a_queued_run_is_cancelled_with_its_engine_run_and_a_running_one_tells_its_agent(self):
        queued = self.request()
        cancelled = self.ok('workflow_run_cancel', {'run_id': queued['id'], 'reason': 'Not needed.'}, ctx=self.lead_ctx)['run']
        self.assertEqual((cancelled['state'], cancelled['result']), ('cancelled', {'reason': 'Not needed.', 'code': 'cancelled'}))
        self.assertEqual((self.engine(queued['id'])['state'], self.record(queued['id'])['engine_settled_at'] is not None), ('cancelled', True))
        self.assertEqual(self.events('workflow_run_cancelled'), [])
        running = self.started()
        self.ok('workflow_run_cancel', {'run_id': running}, ctx=self.owner_ctx)
        (kind, summary, delivered), = self.events('workflow_run_cancelled')
        self.assertEqual((kind, delivered, running in summary), ('workflow_run_cancelled', [(self.worker, 1)], True))
        self.assertEqual(self.engine(running)['state'], 'cancelled')
        self.refused('workflow_run_cancel', {'run_id': running}, ctx=self.owner_ctx, code='invalid_transition')
        self.refused('workflow_run_cancel', {'run_id': queued['id']}, ctx=self.worker_ctx, code='forbidden')

    def test_a_cancellation_while_the_engine_is_busy_is_recorded_and_the_outside_pass_cancels_the_engine_run(self):
        run = self.request()
        cancel = self.operations.engine.cancel

        def busy(engine_run_id):
            raise DomainError('operation_unavailable', 'The workflow store is busy', retryable=True)
        self.operations.engine.cancel = busy
        try:
            self.ok('workflow_run_cancel', {'run_id': run['id']}, ctx=self.owner_ctx)
            self.assertEqual((self.record(run['id'])['state'], self.record(run['id'])['engine_settled_at']), ('cancelled', None))
            self.step()                                               # still busy: left for the next pass
            self.assertIsNone(self.record(run['id'])['engine_settled_at'])
        finally:
            self.operations.engine.cancel = cancel
        self.step()
        self.assertEqual((self.engine(run['id'])['state'], self.record(run['id'])['engine_settled_at'] is not None), ('cancelled', True))


class PolicyTests(RunCase):
    def decision(self, name, role, *, defaults=None, overrides=None):
        from qorqut.composition.policy import resolve_operation_policy
        return resolve_operation_policy(name, defaults or {}, overrides or {}, self.runtime.registry, role_id=role, scope='global').mode

    def test_requests_and_schedules_are_ordubashy_s_alone_and_the_run_s_tools_are_the_agent_s(self):
        from qorqut.composition.policy import (WORKFLOW_RUN_DECISIONS, WORKFLOW_RUN_FINISH, WORKFLOW_RUN_READS, WORKFLOW_RUN_REQUESTS,
                                               WORKFLOW_RUN_STEPS)
        registered = {entry.name for entry in self.runtime.registry.entries()
                      if entry.name.startswith(('workflow_run', 'workflow_schedule', 'workflow_step'))}
        self.assertEqual(registered, WORKFLOW_RUN_REQUESTS | WORKFLOW_RUN_READS | WORKFLOW_RUN_FINISH | WORKFLOW_RUN_STEPS
                         | WORKFLOW_RUN_DECISIONS)
        # The old schedule tools are gone for good: the schedules' tools are ``schedules_*`` (test_schedules_tools).
        self.assertFalse({name for name in (entry.name for entry in self.runtime.registry.entries())
                          if name.startswith('workflow_schedule') or name == 'schedules_workflow_set'})
        roles = ('ordubashy', 'session', 'learning-applier', None)
        for name in WORKFLOW_RUN_REQUESTS | WORKFLOW_RUN_DECISIONS:
            self.assertEqual([self.decision(name, role) for role in roles], ['allow', 'deny', 'deny', 'deny'], name)
        for name in WORKFLOW_RUN_READS | WORKFLOW_RUN_STEPS:
            self.assertEqual([self.decision(name, role) for role in roles], ['allow', 'allow', 'allow', 'deny'], name)
        # Ordubashy is allowed the finish as he is allowed every other tool of a session's, so that a session he starts holds it.
        for name in WORKFLOW_RUN_FINISH:
            self.assertEqual([self.decision(name, role) for role in roles], ['allow', 'allow', 'allow', 'deny'], name)
        # No role file and no override gives a tool to another role; a deny in either is respected.
        self.assertEqual(self.decision('workflow_run_request', 'session', overrides={'workflow_run_request': 'allow'}), 'deny')
        self.assertEqual(self.decision('workflow_run_finish', None, defaults={'workflow_run_finish': 'allow'}), 'deny')
        self.assertEqual(self.decision('workflow_run_finish', 'ordubashy', overrides={'workflow_run_finish': 'deny'}), 'deny')
        self.assertEqual(self.decision('workflow_run_get', 'session', overrides={'workflow_run_get': 'deny'}), 'deny')

    # ----- creating a worker -----------------------------------------------------------------------------------------------

    ROLES = Path(qorqut_agentic.__file__).parent / 'resources' / 'defaults' / 'roles' / 'imported-roles' / 'native' / 'roles'

    def role(self, name):
        """A shipped role as the catalog gives it: its manifest, read from the role file. This fixture registers only some of the host's
        tools, so the defaults the role file gives for the others are left out."""
        manifest = yaml.safe_load((self.ROLES / name / 'role.yaml').read_text(encoding='utf-8'))
        known = {entry.name for entry in self.runtime.registry.entries()}
        manifest['default_tool_policy'] = {tool: mode for tool, mode in manifest['default_tool_policy'].items() if tool in known}
        return NS(manifest=manifest, ref=name)

    def profile(self, role, capabilities, overrides=None):
        return AgentProfile.from_dict({
            'schema_version': 2, 'agent_id': new_id(), 'profile_revision': 1, 'name': role, 'display_name': role, 'status': 'active',
            'runtime': 'claude-code', 'role': {'id': role, 'version': '1.0.0', 'digest': 'sha256:' + '0' * 64},
            'scope': {'kind': 'ecosystem', 'global_capabilities': capabilities}, 'assignment_brief': 'Do the work.', 'plugins': [],
            'tool_policy': {'overrides': overrides or {}}, 'presentation': {}, 'created_at': '2026-12-05T10:00:00Z'},
            self.runtime.registry)

    def workflow_run_modes(self, roles, profile):
        rows = effective_tool_policy(profile, roles[profile.data['role']['id']], self.runtime.registry)
        return {row['canonical_operation']: row['effective_mode'] for row in rows if row['available']
                and row['canonical_operation'].startswith(('workflow_run', 'workflow_schedule', 'workflow_step'))}

    def test_ordubashy_starts_a_session_that_holds_no_deny_for_any_workflow_run_tool_it_is_allowed(self):
        # If workflow_run_finish were the worker's and not his, no worker could be created without a deny for it.
        # A session is made with the manager's own modes as its ceiling (``sessions.grants.clamp``): what it is given is held by him.
        roles = {name: self.role(name) for name in ('ordubashy', 'session')}
        session = self.profile('session', ['read_global_context'])
        manager = self.profile('ordubashy', ['read_global_context', 'manage_agentic_layer', 'manage_ecosystem_agents'])
        held, given = self.workflow_run_modes(roles, manager), self.workflow_run_modes(roles, session)
        self.assertEqual(session.data['tool_policy']['overrides'], {})
        self.assertEqual(set(given), {'workflow_run_get', 'workflow_step_done', 'workflow_run_supply', 'workflow_run_finish'})
        self.assertEqual({name: mode for name, mode in given.items() if mode != 'allow'}, {})
        self.assertEqual({name: held.get(name) for name in given}, given)

    def test_the_owner_reaches_the_requesters_tools_through_the_dashboard_and_the_agents_finish_is_mcp_only(self):
        for entry in self.runtime.registry.entries():
            if entry.name == 'workflow_run_finish':
                self.assertEqual(set(entry.exposure), {'mcp'})
            elif entry.name.startswith(('workflow_run', 'workflow_step')):
                self.assertEqual(set(entry.exposure), {'mcp', 'dashboard'}, entry.name)
        from qorqut.transport import http
        text = Path(http.__file__).read_text(encoding='utf-8')
        from qorqut.composition.policy import (WORKFLOW_RUN_DECISIONS, WORKFLOW_RUN_READS, WORKFLOW_RUN_REQUESTS,
                                               WORKFLOW_RUN_STEPS)
        for name in WORKFLOW_RUN_REQUESTS | WORKFLOW_RUN_READS | WORKFLOW_RUN_STEPS | WORKFLOW_RUN_DECISIONS:
            self.assertIn(f'"{name}"', text)
        self.assertNotIn('"workflow_run_finish"', text)


class InboxTests(RunCase):
    def test_an_event_of_a_workflow_run_is_seen_only_by_the_agent_it_was_required_for(self):
        run = self.request()
        self.due()
        with self.runtime.database.read() as uow:
            event = uow.connection.execute("SELECT * FROM inbox_events WHERE source_type='workflow_runs'").fetchone()
            seen = lambda ctx: inbox.visible(ctx, event, uow)
            self.assertEqual([seen(ctx) for ctx in (self.worker_ctx, self.other, self.lead_ctx, self.owner_ctx, self.permanent)],
                             [True, False, False, False, False])
        self.assertEqual(self.record(run['id'])['state'], 'running')

    def test_the_host_inbox_asks_this_module_for_events_of_this_source(self):
        from qorqut.inbox import service
        self.assertIn("row['source_type'] == 'workflow_runs'", Path(service.__file__).read_text(encoding='utf-8'))


if __name__ == '__main__':
    unittest.main()
