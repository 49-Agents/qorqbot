"""Ordubashy's startup briefing: 40 newest tasks across scopes, 40 pending cards with created_at, Project goals & decisions, 250k budget."""
from datetime import datetime, timedelta, timezone
import json
from types import SimpleNamespace as NS
import unittest
from uuid import uuid4

from qorqut.agents.context import MAX_CONTEXT_CHARACTERS
from qorqut.agents.resolver import start_briefing
from qorqut.agents.roles import ORDUBASHY_ROLE
from qorqut.composition import public_ids as host_public_ids
from qorqut.domains.agent_context import AgentContext
from qorqut.domains.timeline import Timeline
from qorqut.domains.timeline_delivery import TimelineDelivery
from qorqut_operations.application.registry import OperationDescriptor, OperationRegistry
from qorqut_operations.contracts import Principal, plain
from qorqut_operations.roles import LEARNING_APPLIER_ROLE
from qorqut_operations.timeline import filing, state as timeline_state

from test_signoff_scope_lookup import STAMP, Harness

BASE_TIME = datetime(2026, 12, 1, 10, 0, 0, tzinfo=timezone.utc)


class OrdubashyStartupBriefingTests(Harness):
    def setUp(self):
        super().setUp()
        self.step_seconds = 0
        self.tasks.clock = self._tick
        self.signoffs.clock = lambda: self._tick().isoformat().replace('+00:00', 'Z')

        self.subproject, self.archived = sorted(str(uuid4()) for _ in range(2))
        self.worker = str(uuid4())
        with self.db.transaction() as uow:
            uow.connection.execute(
                "UPDATE agent_profiles SET profile_json=? WHERE agent_id=?",
                (json.dumps({'status': 'active', 'role': {'id': ORDUBASHY_ROLE},
                             'scope': {'kind': 'ecosystem', 'project_id': None, 'global_capabilities': ['read_global_context']}}),
                 self.agent))
            uow.connection.execute(
                "UPDATE installation SET management_coordinator_id=? WHERE id='service'", (self.agent,))
            uow.repository('principals').insert(dict(
                id=self.worker, kind='agent', display_name='Worker', active=1, created_at=STAMP, updated_at=STAMP))
            uow.repository('agent_profiles', project_id=None).insert(dict(
                agent_id=self.worker, principal_id=self.worker, name='worker', workspace='/tmp/worker', status='active',
                profile_json={'status': 'active', 'role': {'id': LEARNING_APPLIER_ROLE},
                              'scope': {'kind': 'ecosystem', 'project_id': None, 'global_capabilities': ['read_global_context']}},
                created_at=STAMP, updated_at=STAMP))
            uow.repository('projects').insert({
                'id': self.subproject, 'slug': 'alpha-sub', 'name': 'Alpha Sub', 'workspace': 'alpha/subprojects/alpha-sub',
                'parent_id': self.alpha})
            uow.repository('projects').insert({
                'id': self.archived, 'slug': 'archived-proj', 'name': 'Archived Proj', 'workspace': 'archived-proj',
                'archived_at': STAMP})

        allowed = {self.alpha, self.beta, self.subproject}
        self.agent_ctx = self._ctx_for(self.agent, allowed)
        self.worker_ctx = self._ctx_for(self.worker, allowed)
        self.owner_ctx = self._ctx_for(self.owner, allowed | {self.gamma}, kind='human', source='dashboard')
        self.policy.contexts = {self.owner: self.owner_ctx, self.agent: self.agent_ctx, self.worker: self.worker_ctx}

        self.resolver = NS(
            invocation_context=lambda principal, project_id=None: self.policy.context_for(principal.id, project_id),
            profile=lambda principal, connection=None: (NS(data={'status': 'active'}), None),
            startup_context=None)
        self.app.policy.agent_resolver = self.resolver
        self.app.inbox = NS(
            context=lambda ctx, uow: ctx,
            pending=lambda ctx, uow, after, limit: {'items': [], 'next_cursor': None})

        registry = OperationRegistry(self.registry.entries())
        for descriptor in self.registry.installed():
            registry.register(descriptor)
        self.app.registry = self.registry = registry
        Timeline(NS(application=self.app, registry=self.registry)).register()
        self.agent_context = AgentContext(self.app, self.resolver, clock=self._tick)
        self.agent_context.register(self.registry)
        self.registry.register(OperationDescriptor(
            'inbox_list', {'type': 'object', 'properties': {}}, effect_kind='read', scope_kinds={'global'},
            supports_signoff=False, read=lambda c, a, o, u: {'items': [], 'next_cursor': None}))
        self.registry.freeze()
        self.resolver.startup_context = self.agent_context

    def _tick(self):
        self.step_seconds += 1
        return BASE_TIME + timedelta(seconds=self.step_seconds)

    def _ctx_for(self, principal_id, allowed, *, kind='agent', source='mcp'):
        base = self.owner_ctx if kind == 'human' else self.agent_ctx
        return type(base)(
            Principal(principal_id, kind), allowed_project_ids=frozenset(allowed),
            global_capabilities={'read_global_context'}, profile_revision=1, source=source)

    def _create_task(self, assignee, project, title, *, status='open', snoozed_until=None):
        args = {'title': title, 'status': status, 'assignee_ids': [assignee]}
        if project is None:
            args['scope'] = 'global'
        if snoozed_until is not None:
            args['snoozed_until'] = snoozed_until
        result = self.call('tasks_create', args, ctx=self.agent_ctx, **({'project_id': project} if project else {}))
        self.assertEqual(result.status, 'ok', result.to_dict())
        return plain(result.data['task'])

    def _bootstrap(self, agent_id, *, mandatory=''):
        return self.agent_context.bootstrap(
            Principal(agent_id, 'agent'),
            {'project_id': None, 'mandatory_context': {'rendered': mandatory}},
            include_material=True)

    @staticmethod
    def _inventory(briefing):
        return briefing['material']['startup_inventory']

    def test_coordinator_gets_40_newest_open_tasks_across_scopes_and_rest_cursor(self):
        blockers = {scope: self._create_task(self.worker, scope, f'Blocker {idx}', status='open')
                    for idx, scope in enumerate((None, self.alpha, self.beta))}
        closed = self._create_task(self.agent, None, 'Closed task', status='open')
        done = self.call('tasks_complete', {'scope': 'global', 'task_id': closed['id'], 'result': 'Finished'},
                         ctx=self.agent_ctx)
        self.assertEqual(done.status, 'ok', done.to_dict())
        created = []
        scopes = (None, self.alpha, self.beta)
        for index in range(45):
            project = scopes[index % 3]
            status = ('open', 'working', 'waiting', 'blocked')[index % 4]
            snooze = '2026-12-20T09:00:00Z' if (index == 44 or status == 'waiting') else None
            args = {'title': f'Task {index:02d}', 'status': status, 'assignee_ids': [self.agent],
                    **({'scope': 'global'} if project is None else {}),
                    **({'snoozed_until': snooze} if snooze else {}),
                    **({'blocked_by': [blockers[project]['id']]} if status == 'blocked' else {})}
            res = self.call('tasks_create', args, ctx=self.agent_ctx, **({'project_id': project} if project else {}))
            self.assertEqual(res.status, 'ok', res.to_dict())
            created.append(plain(res.data['task']))

        briefing = self._bootstrap(self.agent)
        inventory = self._inventory(briefing)
        shown_ids = [row['id'] for row in inventory['tasks']]
        expected_ids = [row['id'] for row in reversed(created[-40:])]
        self.assertEqual(shown_ids, expected_ids)
        self.assertEqual(set(inventory['tasks'][0]),
                         {'id', 'title', 'status', 'revision', 'due', 'snoozed_until', 'snoozed',
                          'project_name', 'project_id', 'blocked'})
        cursor = inventory['next_cursor']
        self.assertIn(
            f'Tasks: showing 40 of 45 open tasks you hold; read the rest with '
            f'agent_context_get(inventory=true, inventory_after="{cursor}", inventory_limit=50).',
            briefing['rendered'])

        # The named rest call returns the exact 5 remaining open tasks.
        rest = self.call('agent_context_get', {'inventory': True, 'inventory_after': cursor, 'inventory_limit': 50})
        self.assertEqual(rest.status, 'ok', rest.to_dict())
        rest_ids = {row['id'] for row in rest.data['tasks']}
        self.assertEqual(rest_ids, {row['id'] for row in created[:5]})
        self.assertTrue(rest.data['complete'])

    def test_coordinator_cards_show_pending_only_with_created_at_and_rest_cursor(self):
        cards = [self.ask(scope, f'card-{i:02d}', title=f'Card {i:02d}')
                 for i, scope in enumerate((None, self.alpha, self.beta, None, self.alpha))]
        # Answer 2 of the 5 cards so only 3 remain pending.
        for card in (cards[1], cards[3]):
            done = self.signoffs.respond(
                self._ctx_for(self.owner, {self.alpha, self.beta}, kind='human', source='dashboard')
                if card['review_project_id'] is None else
                type(self.owner_ctx)(Principal(self.owner, 'human'), project_id=card['review_project_id'],
                                     allowed_project_ids=frozenset({self.alpha, self.beta}), source='dashboard'),
                card['id'], proposal_revision=card['proposal_revision'], payload_hash=card['payload_hash'],
                expected_status_revision=card['status_revision'], idempotency_key=str(uuid4()), notes='Answered')
            self.assertEqual(done.status, 'ok', done.to_dict())

        small = self._bootstrap(self.agent)
        small_cards = self._inventory(small)['signoffs']
        self.assertEqual([row['id'] for row in small_cards], [cards[0]['id'], cards[2]['id'], cards[4]['id']])
        for row in small_cards:
            self.assertIn('created_at', row)
            self.assertIn('updated_at', row)
            self.assertEqual(row['state'], 'pending')
        self.assertNotIn('Cards: showing', small['rendered'])

        # Add 39 more pending cards (42 pending total).
        extra = [self.ask((None, self.alpha, self.beta)[i % 3], f'extra-{i:02d}', title=f'Extra {i:02d}')
                 for i in range(39)]
        all_pending = [cards[0], cards[2], cards[4], *extra]
        large = self._bootstrap(self.agent)
        large_cards = self._inventory(large)['signoffs']
        self.assertEqual([row['id'] for row in large_cards], [row['id'] for row in all_pending[:40]])
        prefix = f'Cards: showing 40 of 42 pending cards you raised; read the rest with '
        line = next(line for line in large['rendered'].splitlines() if line.startswith(prefix))
        self.assertIn(f'signoffs_list(scope="global", proposer_principal_id="{self.agent}", states=["pending"], cursor="', line)
        cursor = line.split('cursor="', 1)[1].split('"', 1)[0]

        rest = self.call('signoffs_list', {
            'scope': 'global', 'proposer_principal_id': self.agent, 'states': ['pending'], 'cursor': cursor, 'limit': 50})
        self.assertEqual(rest.status, 'ok', rest.to_dict())
        self.assertEqual([row['id'] for row in rest.data['items']], [row['id'] for row in all_pending[40:]])
        self.assertFalse(rest.data['has_more'])

    def test_projects_section_shows_goals_and_decisions_without_deliveries(self):
        with self.db.transaction() as uow:
            filing.write(uow.connection, {'type': 'project', 'id': self.alpha, 'project_id': self.alpha}, [
                {'action': 'add', 'kind': 'goal', 'text': 'Ship Alpha v1'},
                {'action': 'add', 'kind': 'decision', 'text': 'Keep SQLite'},
                {'action': 'add', 'kind': 'decision', 'text': 'Drop legacy route'},
                {'action': 'add', 'kind': 'fact', 'text': 'Alpha internal fact'},
                {'action': 'add', 'kind': 'progress', 'text': 'Alpha progress note'},
            ], [], created_by=self.agent, at='2026-12-05T10:00:00Z')
            # Remove the second decision; it must be absent from the briefing.
            entries = timeline_state.entry_rows(uow.connection, {'type': 'project', 'id': self.alpha, 'project_id': self.alpha})
            drop_id = next(row['id'] for row in entries if row['text'] == 'Drop legacy route')
            filing.write(uow.connection, {'type': 'project', 'id': self.alpha, 'project_id': self.alpha}, [
                {'action': 'remove', 'entry_id': drop_id, 'reason': 'superseded'},
                {'action': 'ask', 'text': 'Should we rename?', 'blocking': False, 'raised_by': 'coordinator'},
            ], [], created_by=self.agent, at='2026-12-06T10:00:00Z')
            filing.write(uow.connection, {'type': 'project', 'id': self.subproject, 'project_id': self.subproject}, [
                {'action': 'add', 'kind': 'decision', 'text': 'Subproject rule'},
            ], [], created_by=self.agent, at='2026-12-07T10:00:00Z')
            filing.write(uow.connection, {'type': 'project', 'id': self.archived, 'project_id': self.archived}, [
                {'action': 'add', 'kind': 'goal', 'text': 'Archived goal'},
            ], [], created_by=self.agent, at='2026-12-04T10:00:00Z')

        briefing = self._bootstrap(self.agent)
        rendered = briefing['rendered']
        section = rendered[rendered.index('Projects: goals and decisions that hold now'):]

        with self.db.read() as uow:
            alpha_entries = timeline_state.state(uow.connection, {'type': 'project', 'id': self.alpha, 'project_id': self.alpha})
            sub_entries = timeline_state.state(uow.connection, {'type': 'project', 'id': self.subproject, 'project_id': self.subproject})
            names = host_public_ids.names(uow, [
                ('timeline', alpha_entries['goal']['id']),
                ('timeline', alpha_entries['decisions'][0]['id']),
                ('timeline', sub_entries['decisions'][0]['id']),
            ])
            deliveries = uow.connection.execute("SELECT COUNT(*) FROM timeline_deliveries").fetchone()[0]

        self.assertEqual(deliveries, 0)
        self.assertIn(f'Goal: [{names[alpha_entries["goal"]["id"]]}] Ship Alpha v1 (5 Dec)', section)
        self.assertIn(f'- [{names[alpha_entries["decisions"][0]["id"]]}] Keep SQLite (5 Dec)', section)
        self.assertIn(f'- [{names[sub_entries["decisions"][0]["id"]]}] Subproject rule (7 Dec)', section)
        self.assertNotIn('Drop legacy route', section)
        self.assertNotIn('Alpha internal fact', section)
        self.assertNotIn('Alpha progress note', section)
        self.assertNotIn('Should we rename?', section)
        self.assertNotIn('Archived Proj', section)
        self.assertNotIn('Archived goal', section)
        self.assertLess(section.index('Project "Alpha":'), section.index('Project "Alpha Sub":'))
        self.assertTrue(section.endswith('Projects with no goal or decision: Beta'))

        # Subsequent tasks_get still delivers facts and progress in full because no timeline_deliveries rows were written.
        task = self._create_task(self.agent, self.alpha, 'Alpha work')
        chain = TimelineDelivery(NS(database=self.db)).chain(self.agent, str(uuid4()), task)
        self.assertIn('Facts:\n', chain)
        self.assertIn('Alpha internal fact', chain)
        self.assertIn('Progress: Alpha progress note', chain)

    def test_a_start_text_is_recorded_for_its_conversation_only_when_it_holds_what_stands_now(self):
        item = {'type': 'project', 'id': self.alpha, 'project_id': self.alpha}
        conversation, other, session = str(uuid4()), str(uuid4()), str(uuid4())

        def file(kind, text):
            with self.db.transaction() as uow:
                filing.write(uow.connection, item, [{'action': 'add', 'kind': kind, 'text': text}], [],
                             created_by=self.agent, at='2026-12-05T10:00:00Z')
        file('decision', 'Keep SQLite')
        file('fact', 'Alpha internal fact')
        with self.db.transaction() as uow:
            uow.connection.execute(
                "INSERT INTO native_sessions(id,agent_id,provider,conversation_id,generation,transport,process_pid,process_started,"
                "observed_at,verified_at) VALUES(?,?,'claude',?,1,'managed',1,'1',?,?)", (session, self.agent, conversation, STAMP, STAMP))
        task = self._create_task(self.agent, self.alpha, 'Alpha work')
        delivery = self.resolver.timeline_delivery = TimelineDelivery(NS(database=self.db))
        first = lambda who: delivery.chain(self.agent, who, task).split('\n\n')[0]
        text = 'You were woken.\n\n<start>\n' + self._bootstrap(self.agent)['rendered'] + '\n</start>'

        self.agent_context.opened(self.agent, session, 'You were woken.')
        self.assertIn('Keep SQLite', first(conversation))
        delivery.reset(self.agent, conversation)
        self.agent_context.opened(self.agent, session, text)
        self.assertNotIn('Keep SQLite', first(conversation))
        self.assertIn('Keep SQLite', first(other))
        delivery.reset(self.agent, conversation)
        # A decision filed between composing the text and the opening: the text no longer holds what stands.
        file('decision', 'Ship on Fridays')
        self.agent_context.opened(self.agent, session, text)
        self.assertIn('Ship on Fridays', first(conversation))
        self.assertIn('Keep SQLite', first(str(uuid4())))

    def test_non_coordinator_startup_is_unchanged(self):
        for i in range(7):
            self._create_task(self.worker, None, f'Worker task {i}')
            self.ask(None, f'worker-card-{i}', ctx=self.worker_ctx, title=f'Worker Card {i}')
        with self.db.transaction() as uow:
            filing.write(uow.connection, {'type': 'project', 'id': self.alpha, 'project_id': self.alpha}, [
                {'action': 'add', 'kind': 'goal', 'text': 'Hidden from worker startup'},
            ], [], created_by=self.agent, at='2026-12-05T10:00:00Z')

        briefing = self._bootstrap(self.worker)
        inventory = self._inventory(briefing)
        self.assertEqual(len(inventory['tasks']), 5)
        self.assertEqual(len(inventory['signoffs']), 5)
        for row in inventory['signoffs']:
            self.assertNotIn('created_at', row)
        self.assertNotIn('Projects: goals and decisions that hold now', briefing['rendered'])
        self.assertNotIn('Tasks: showing', briefing['rendered'])
        self.assertNotIn('Cards: showing', briefing['rendered'])

    def test_250000_budget_is_used_by_start_briefing_reserve(self):
        self.assertEqual(MAX_CONTEXT_CHARACTERS, 250000)
        body = 'b' * 170000
        resolver = NS(
            startup_context=NS(bootstrap=lambda principal, data, include_material=False: {
                'rendered': body, 'character_count': len(body), 'compact': True}),
            activity=NS(startup=lambda principal, data, include_material=False: 'TEAM'),
            management=NS(startup=lambda principal, data, include_material=False: 'INTAKE'),
        )
        # 170k briefing + TEAM/INTAKE fits in 250,000 - 2048 (and would not have fit in 160,000).
        fits = start_briefing(resolver, Principal(self.agent, 'agent'), {'mandatory_context': {'rendered': 'm' * 10000}})
        self.assertIn(body, fits['rendered'])

        # Exceeding 250,000 - len(mandatory) - 2048 falls back to the pointer line.
        overflow = start_briefing(resolver, Principal(self.agent, 'agent'), {'mandatory_context': {'rendered': 'm' * 80000}})
        self.assertTrue(overflow['rendered'].startswith('Before work, call agent_context_get(inventory=true)'))


if __name__ == '__main__':
    unittest.main()
