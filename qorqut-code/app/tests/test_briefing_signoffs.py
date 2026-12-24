"""The full agent configuration shows the caller's own Signoffs in the selected scope, and nothing it may not read.

Every case goes through the real ``agent_config_get`` operation, the real Work Briefing and the real Signoff readers on a
temporary store. Only the configuration resolver is a stand-in: it answers the caller's context and the tools the test's
policy leaves it."""
import asyncio
import json
import unittest
from contextlib import contextmanager
from dataclasses import replace
from types import SimpleNamespace as NS
from unittest.mock import patch
from uuid import uuid4

from qorqut.agents.briefing import MAX_CONTEXT_CHARACTERS
from qorqut.agents.operations import AgentOperations
from qorqut.transport import mcp
from qorqut_agentic.behavior.seeds import runtime_defaults
from qorqut_operations.application.registry import OperationRegistry
from qorqut_operations.contracts import DomainError, Principal, plain
from qorqut_operations.records import public_ids
from qorqut_operations.roles import GLOBAL_WORKER_ROLE
from test_signoff_scope_lookup import STAMP, Harness

SIGNOFF_READS = ('signoffs_list', 'signoffs_get')
SECTION = 'Decisions And Outcomes'
LIMIT = 25


class BriefingSignoffTests(Harness):
    def setUp(self):
        super().setUp()
        # The fixture's own registry is frozen; it is reopened so the agent tools can join it.
        registry = OperationRegistry(self.registry.entries())
        for descriptor in self.registry.installed():
            registry.register(descriptor)
        self.app.registry = self.registry = registry
        self.mandatory = 'Core'
        # Modes the configuration reports although the policy has changed since: ``{operation: mode}``.
        self.reported = {}
        self.resolver = NS(registry=registry, work_briefing=None,
            invocation_context=lambda principal, project_id=None: self.policy.context_for(principal.id, project_id),
            resolve_agent_config=lambda principal, project_id=None: NS(to_dict=lambda: self.config(principal.id, project_id)),
            require_agentic_view=lambda: NS(runtime_instructions=runtime_defaults))
        self.resolver.briefing = lambda principal, config: self.resolver.work_briefing.build(principal, config)
        AgentOperations(self.resolver).register(registry, self.app)
        registry.freeze()
        self.policy.agent_resolver = self.resolver
        self.peer = str(uuid4())
        with self.db.transaction() as uow:
            uow.repository('principals').insert({'id': self.peer, 'kind': 'agent', 'display_name': 'Peer', 'active': 1,
                                                 'created_at': STAMP, 'updated_at': STAMP})
            uow.repository('agent_profiles', project_id=None).insert({
                'agent_id': self.peer, 'principal_id': self.peer, 'name': 'peer', 'workspace': '/tmp/peer',
                'status': 'active', 'profile_json': {'status': 'active', 'role': {'id': GLOBAL_WORKER_ROLE}, 'scope': {
                    'kind': 'ecosystem', 'project_id': None, 'global_capabilities': ['read_global_context']}},
                'created_at': STAMP, 'updated_at': STAMP})
        self.peer_ctx = replace(self.agent_ctx, principal=Principal(self.peer, 'agent'))
        self.policy.contexts[self.peer] = self.peer_ctx

    # -- helpers ---------------------------------------------------------------------------------------------------

    def config(self, principal_id, project_id):
        def mode(name):
            return self.reported.get(name) or self.policy.modes.get((principal_id, project_id, name), 'allow')
        return {'role': {'id': GLOBAL_WORKER_ROLE}, 'project_id': project_id,
                'mandatory_context': {'rendered': self.mandatory},
                'tools': [{'canonical_operation': name, 'available': True, 'effective_mode': mode(name)} for name in SIGNOFF_READS]}

    def proposals(self):
        """Own proposals in every scope, a peer's beside them, and one of its own in a project it has since lost."""
        wide = replace(self.agent_ctx, allowed_project_ids={self.alpha, self.beta, self.gamma})
        self.rows = {}
        for key, project, ctx in (('home-one', None, None), ('home-two', None, None), ('alpha-one', self.alpha, None),
                                  ('alpha-two', self.alpha, None), ('beta-one', self.beta, None),
                                  ('gamma-lost', self.gamma, wide), ('peer-home', None, self.peer_ctx),
                                  ('peer-alpha', self.alpha, self.peer_ctx)):
            self.rows[key] = self.ask(project, key, ctx=ctx, title=f'Title of {key}', explanation=f'Body of {key}')
        return self.rows

    def answer(self, key, text):
        row = self.rows[key]
        done = self.signoffs.respond(replace(self.owner_ctx, project_id=row['review_project_id']), row['id'],
            proposal_revision=row['proposal_revision'], payload_hash=row['payload_hash'],
            expected_status_revision=row['status_revision'], idempotency_key=str(uuid4()), notes=text)
        self.assertEqual(done.status, 'ok', done.to_dict())

    def full(self, project=None, ctx=None, **options):
        result = self.call('agent_config_get', {}, ctx, **({'project_id': project} if project else {}), **options)
        self.assertEqual(result.status, 'ok', result.to_dict())
        data = plain(result.data)
        self.assertEqual(data['effective_config']['project_id'], project)
        return data

    def briefing(self, project=None, ctx=None):
        briefing = self.full(project, ctx)['work_briefing']
        self.assertTrue(briefing['read_only'])
        self.assertEqual(briefing['character_count'], len(briefing['rendered']))
        return briefing

    @contextmanager
    def signoff_reads(self):
        """The Signoff reads the application authorizes while the block runs: operation, selected project, namespace."""
        seen, authorize = [], self.app.authorize

        def record(context, descriptor, targets, uow, **options):
            if descriptor.name in SIGNOFF_READS:
                seen.append((descriptor.name, context.principal_id, context.project_id, options.get('namespace')))
            return authorize(context, descriptor, targets, uow, **options)
        with patch.object(self.app, 'authorize', record):
            yield seen

    def names(self, row):
        """Everything that identifies or quotes one proposal: both ids, its title and its body."""
        with self.db.read() as uow:
            public = public_ids.registered(uow.connection, row['id'])
        key = row['request_key']
        return [text for text in (row['id'], public, f'Title of {key}', f'Body of {key}', key) if text]

    def absent(self, briefing, *keys, also=()):
        text = json.dumps(briefing, ensure_ascii=False)
        for key in keys:
            for name in self.names(self.rows[key]):
                self.assertNotIn(name, text, key)
        for name in also:
            self.assertNotIn(name, text)

    def shown(self, briefing):
        found = {key for key in self.rows if f'Title of {key}' in briefing['rendered']}
        self.assertEqual(briefing['included_counts'].get(SECTION, 0), len(found))
        self.assertEqual(briefing['omitted_counts'], {})
        return found

    def scopes(self):
        return {'Global': None, 'Alpha': self.alpha}

    # -- permitted ---------------------------------------------------------------------------------------------------

    def test_no_proposals_is_a_complete_briefing_without_the_section(self):
        for scope, project in self.scopes().items():
            with self.subTest(scope=scope):
                briefing = self.briefing(project)
                self.assertIn('# Live Work Briefing', briefing['rendered'])
                self.assertNotIn('## ' + SECTION, briefing['rendered'])
                self.assertNotIn(SECTION, briefing['included_counts'])
                self.assertEqual(briefing['omitted_counts'], {})
                self.assertNotIn('signoffs_list: ', briefing['rendered'])

    def test_global_shows_own_proposals_in_every_reachable_scope_and_a_project_only_its_own(self):
        self.proposals()
        expected = {None: {'home-one', 'home-two', 'alpha-one', 'alpha-two', 'beta-one'},
                    self.alpha: {'alpha-one', 'alpha-two'}, self.beta: {'beta-one'}}
        names = {None: 'Global', self.alpha: 'Alpha', self.beta: 'Beta'}
        for project, keys in expected.items():
            with self.subTest(scope=names[project]):
                briefing = self.briefing(project)
                self.assertEqual(self.shown(briefing), keys)
                self.absent(briefing, *(self.rows.keys() - keys))
                # The same proposals the caller's own list tool answers in that scope.
                scope = {} if project else {'scope': 'global'}
                listed = self.call('signoffs_list', {**scope, 'proposer_principal_id': self.agent},
                                   **({'project_id': project} if project else {}))
                self.assertEqual({row['id'] for row in listed.data['items']}, {self.rows[key]['id'] for key in keys})
                for key in keys:
                    with self.db.read() as uow:
                        public = public_ids.registered(uow.connection, self.rows[key]['id'])
                    self.assertIn(f'signoffs_get(signoff_id={public})', briefing['rendered'])
        # Another caller's briefing is filtered to that caller in the same way.
        self.assertEqual(self.shown(self.briefing(None, self.peer_ctx)), {'peer-home', 'peer-alpha'})
        self.assertEqual(self.shown(self.briefing(self.alpha, self.peer_ctx)), {'peer-alpha'})

    def test_both_reads_use_the_callers_context_in_the_selected_namespace(self):
        self.proposals()
        for project, namespace, count in ((None, 'global', 5), (self.alpha, 'project:' + self.alpha, 2)):
            with self.subTest(scope=namespace.split(':')[0]), self.signoff_reads() as seen:
                self.full(project)
                self.assertEqual(seen, [(name, self.agent, project, namespace)
                                        for name in ('signoffs_list', *['signoffs_get'] * count)])

    def test_a_permitted_detail_is_rendered_with_what_the_list_leaves_out(self):
        self.proposals()
        self.answer('alpha-one', 'Take the Thursday date.')
        with self.db.transaction() as uow:
            uow.connection.execute("UPDATE signoffs SET error_json=? WHERE id=?", (json.dumps(
                {'code': 'provider_failed', 'message': 'The venue refused the hold'}), self.rows['alpha-two']['id']))
        listed = self.call('signoffs_list', {}, project_id=self.alpha)
        self.assertNotIn('The venue refused the hold', json.dumps(plain(listed.data)))
        for scope, project in self.scopes().items():
            with self.subTest(scope=scope):
                rendered = self.briefing(project)['rendered']
                self.assertIn('"state": "answered"', rendered)
                self.assertIn('"decision_state": "answered"', rendered)
                self.assertIn('Take the Thursday date.', rendered)
                self.assertIn('The venue refused the hold', rendered)

    # -- denied or unavailable -----------------------------------------------------------------------------------------

    def test_an_ungranted_list_or_detail_names_no_proposal(self):
        self.proposals()
        self.answer('home-one', 'Private answer')
        self.answer('alpha-one', 'Private answer')
        for denied in SIGNOFF_READS:
            for mode in ('deny', 'signoff'):
                for scope, project in self.scopes().items():
                    with self.subTest(scope=scope, denied=denied, mode=mode), \
                            patch.dict(self.policy.modes, {(self.agent, project, denied): mode}):
                        briefing = self.briefing(project)
                        self.assertEqual(self.shown(briefing), set())
                        self.absent(briefing, *self.rows, also=('Private answer',))
                        self.assertIn(f'{denied}: not available under current grants; no data loaded.', briefing['rendered'])

    def test_a_denial_after_the_configuration_was_resolved_names_no_proposal(self):
        self.proposals()
        self.answer('home-one', 'Private answer')
        self.answer('alpha-one', 'Private answer')
        self.reported = dict.fromkeys(SIGNOFF_READS, 'allow')
        for denied in SIGNOFF_READS:
            for scope, project in self.scopes().items():
                with self.subTest(scope=scope, denied=denied), \
                        patch.dict(self.policy.modes, {(self.agent, project, denied): 'deny'}):
                    briefing = self.briefing(project)
                    self.assertEqual(self.shown(briefing), set())
                    self.absent(briefing, *self.rows, also=('Private answer',))
                    self.assertIn(f'{denied}: source unavailable (policy_denied)', briefing['rendered'])

    def test_one_unavailable_detail_is_left_out_and_the_others_stay(self):
        self.proposals()
        hidden, read = self.rows['alpha-one']['id'], self.signoffs._row

        def row(context, signoff_id, uow):
            if signoff_id == hidden:
                raise DomainError('not_found', 'Proposal does not exist in this review scope')
            return read(context, signoff_id, uow)
        for scope, project in self.scopes().items():
            with self.subTest(scope=scope):
                with patch.object(self.signoffs, '_row', row):
                    briefing = self.briefing(project)
                self.assertEqual(self.shown(briefing),
                                 {'alpha-two'} if project else {'home-one', 'home-two', 'alpha-two', 'beta-one'})
                self.absent(briefing, 'alpha-one')
                self.assertIn('signoffs_get: source unavailable (not_found)', briefing['rendered'])

    def test_a_restricted_caller_sees_only_the_scopes_it_still_holds(self):
        self.proposals()
        # Without the Global read capability there is no Global list; the selected project is unchanged.
        self.policy.contexts[self.agent] = replace(self.agent_ctx, global_capabilities=frozenset())
        briefing = self.briefing(None, self.policy.contexts[self.agent])
        self.assertEqual(self.shown(briefing), set())
        self.absent(briefing, *self.rows)
        self.assertIn('signoffs_list: source unavailable (forbidden)', briefing['rendered'])
        # One project fewer in reach: Global loses that project's rows, and selecting it is refused.
        narrowed = self.policy.contexts[self.agent] = replace(self.agent_ctx, allowed_project_ids=frozenset({self.alpha}))
        briefing = self.briefing(None, narrowed)
        self.assertEqual(self.shown(briefing), {'home-one', 'home-two', 'alpha-one', 'alpha-two'})
        self.absent(briefing, 'beta-one', 'gamma-lost', 'peer-home', 'peer-alpha')
        self.assertEqual(self.shown(self.briefing(self.alpha, narrowed)), {'alpha-one', 'alpha-two'})
        lost = self.call('agent_config_get', {}, narrowed, project_id=self.beta)
        self.assertEqual((lost.status, lost.error['code']), ('error', 'forbidden'))
        self.absent(lost.to_dict(), *self.rows)

    # -- compact -------------------------------------------------------------------------------------------------------

    def test_compact_configuration_reads_nothing_for_the_briefing(self):
        self.proposals()
        for scope, project in self.scopes().items():
            with self.subTest(scope=scope):
                with self.signoff_reads() as seen, \
                        patch.object(self.resolver.work_briefing, 'build', side_effect=AssertionError('briefing built')):
                    data = self.full(project, omit_work_briefing=True)
                self.assertNotIn('work_briefing', data)
                self.assertEqual(seen, [])
                self.absent(data, *self.rows)

    def test_the_mcp_route_builds_the_briefing_only_for_full_detail(self):
        self.proposals()
        base = self.agent_ctx
        runtime = NS(registry=self.registry, application=self.app, database=self.db,
            agent_context=lambda principal, *, diagnostic=False, project_id=None, session_registration_id=None,
            review_project_id=None: replace(base, project_id=project_id, review_project_id=review_project_id))
        transport = mcp.MCPTransport(runtime, None, None)
        actor = NS(principal=base.principal, registration_id=None, credential_id=str(uuid4()),
                   delegation_binding_id=None, delegation_assignment_id=None, delegation_generation=None)
        for scope, project in self.scopes().items():
            with self.subTest(scope=scope):
                selected = {'project_id': project} if project else {}
                for detail in ('compact', 'summary', 'context', 'full'):
                    with self.signoff_reads() as seen:
                        result = asyncio.run(transport._single_result(
                            'agent_config_get', {**selected, 'response_detail': detail}, actor))
                    self.assertEqual(result['status'], 'ok', result)
                    if detail == 'full':
                        self.assertEqual(self.shown(result['data']['work_briefing']), {'alpha-one', 'alpha-two'} if project else
                                         {'home-one', 'home-two', 'alpha-one', 'alpha-two', 'beta-one'})
                    else:
                        self.assertNotIn('work_briefing', result['data'])
                        self.assertEqual(seen, [], detail)
                        self.absent(result, *self.rows)

    # -- limits --------------------------------------------------------------------------------------------------------

    def test_more_proposals_than_one_page_are_counted_and_pointed_to(self):
        for index in range(LIMIT + 2):
            self.ask(self.alpha, f'many-{index:02}', title=f'Many {index:02}')
        for scope, project in self.scopes().items():
            with self.subTest(scope=scope):
                with self.signoff_reads() as seen:
                    briefing = self.briefing(project)
                self.assertEqual([name for name, *_ in seen], ['signoffs_list', *['signoffs_get'] * LIMIT])
                included, omitted = briefing['included_counts'][SECTION], briefing['omitted_counts'].get(SECTION, 0)
                self.assertEqual(included + omitted, LIMIT)
                self.assertEqual(briefing['rendered'].count('"title": "Many '), included)
                self.assertIn('signoffs_list has more results for ', briefing['rendered'])

    def test_a_small_budget_keeps_the_text_inside_it_and_says_what_it_left_out(self):
        for index in range(6):
            self.ask(self.alpha, f'many-{index:02}', title=f'Many {index:02} ' + 'x' * 100)
        for scope, project in self.scopes().items():
            with self.subTest(scope=scope):
                self.mandatory = ''
                whole = self.briefing(project)
                self.assertEqual(whole['included_counts'][SECTION], 6)
                # Room for the header, the reserved notices and about half of the proposals.
                header = whole['rendered'].index('\n\n## ' + SECTION)
                section = whole['rendered'].index('\n\n## Coverage And Omissions') - header
                self.mandatory = 'm' * (MAX_CONTEXT_CHARACTERS - 2 - (header + 5000 + section // 2))
                some = self.briefing(project)
                self.assertLessEqual(len(some['rendered']), MAX_CONTEXT_CHARACTERS - len(self.mandatory) - 2)
                included, omitted = some['included_counts'][SECTION], some['omitted_counts'][SECTION]
                self.assertEqual(included + omitted, 6)
                self.assertGreater(included, 0)
                self.assertGreater(omitted, 0)
                self.assertIn(f'Budget-excluded records by section: {{"{SECTION}": {omitted}}}', some['rendered'])
                self.assertEqual(some['rendered'].count('"title": "Many '), included)
                # No room at all: the briefing says so and names no proposal.
                self.mandatory = 'm' * (MAX_CONTEXT_CHARACTERS - 2 - 500)
                none = self.briefing(project)
                self.assertIn('Insufficient remaining budget', none['rendered'])
                self.assertNotIn('Many ', none['rendered'])


if __name__ == '__main__':
    unittest.main()
