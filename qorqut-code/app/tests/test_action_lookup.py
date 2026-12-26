"""An Action tool that changes one Action needs only its action_id: the project that stores it is found from the row."""
from dataclasses import replace
import unittest
from unittest.mock import patch
from uuid import uuid4

from qorqut_operations.actions.lookup import ActionLookup
from qorqut_operations.contracts import DomainError, InvocationContext, Principal, plain

from test_action_task_lookup import Harness

CHANGING = ('actions_correct', 'actions_withdraw', 'actions_comment', 'actions_follow')


class ActionLookupTests(Harness):
    def working_in(self, project):
        return InvocationContext(Principal(self.agent, 'agent'), allowed_project_ids={self.alpha, self.beta},
                                 project_id=project, profile_revision=1, source='mcp')

    def stored_in(self, project):
        """A project-operational Action stored in ``project`` and linked to it, recorded by the agent while working in that project."""
        return self.recorded(self.working_in(project))['action_id']

    def shared(self, *projects):
        return self.recorded(category='project-operational', project_ids=list(projects))['action_id']

    def located(self, ctx, action_id):
        with self.db.read() as uow:
            return ActionLookup()(ctx, {'action_id': action_id}, uow)

    def test_every_changing_operation_takes_the_hook(self):
        for name in CHANGING:
            self.assertIsInstance(self.registry.get(name).locate_scope, ActionLookup, name)
        for name in ('actions_get', 'actions_list', 'actions_thread_get', 'actions_record'):
            self.assertIsNone(self.registry.get(name).locate_scope, name)

    def test_an_action_stored_in_a_reachable_project_runs_there(self):
        in_alpha, in_beta = self.stored_in(self.alpha), self.stored_in(self.beta)
        self.assertEqual(self.located(self.agent_ctx, in_alpha)[1], 'project:' + self.alpha)
        self.assertEqual(self.located(self.agent_ctx, in_beta)[1], 'project:' + self.beta)

    def test_a_global_action_runs_in_global(self):
        action = self.recorded(category='global-operational')['action_id']
        self.assertEqual(self.located(self.agent_ctx, action)[1], 'global')

    def test_a_shared_global_action_runs_in_global_whichever_project_it_is_shared_with(self):
        action = self.shared(self.alpha, self.beta)
        self.assertEqual(self.located(self.agent_ctx, action)[1], 'global')

    def test_the_selected_project_stands(self):
        in_alpha = self.stored_in(self.alpha)
        arguments, namespace = self.located(self.working_in(self.beta), in_alpha)
        self.assertEqual((arguments, namespace), ({'action_id': in_alpha}, None))

    def test_an_action_the_caller_cannot_see_is_not_found_without_detail(self):
        with self.db.transaction() as uow:
            hidden = str(uuid4())
            uow.repository('action_logs', project_id=self.gamma).insert(dict(
                id=hidden, category='project-operational', action_text='Closed the account.', performed_by=self.agent,
                recorded_by=self.agent, origin='agent', occurred_at='2026-11-10T12:00:00Z', refs_json={},
                created_at='2026-11-10T12:00:00Z', updated_at='2026-11-10T12:00:00Z'))
            uow.connection.execute('INSERT INTO action_projects(action_id,project_id,created_at) VALUES(?,?,?)',
                                   (hidden, self.gamma, '2026-11-10T12:00:00Z'))
        for action_id in (hidden, str(uuid4())):
            with self.assertRaises(DomainError) as raised:
                self.located(self.agent_ctx, action_id)
            self.assertEqual((raised.exception.code, raised.exception.message), ('not_found', 'Action does not exist'))
            self.assertFalse(raised.exception.details)

    def test_an_mcp_agent_without_a_project_changes_an_action_by_its_id(self):
        in_alpha = self.stored_in(self.alpha)
        key = str(uuid4())
        withdrawn = self.call('actions_withdraw', {'action_id': in_alpha}, self.agent_ctx,
                              idempotency_key=key, expected_revision=1)
        self.assertEqual(withdrawn.status, 'ok', withdrawn.to_dict())
        self.assertTrue(withdrawn.data['action']['withdrawn'])
        self.assertEqual(self.receipts(key), ['project:' + self.alpha])

    def test_a_dashboard_caller_without_a_project_changes_an_action_by_its_id(self):
        shared = self.shared(self.alpha)
        key = str(uuid4())
        corrected = self.call('actions_correct', {'action_id': shared, 'text': 'Sent the corrected email.'},
                              replace(self.owner_ctx, source='dashboard'), idempotency_key=key, expected_revision=1)
        self.assertEqual(corrected.status, 'ok', corrected.to_dict())
        self.assertEqual(plain(corrected.data['action'])['text'], 'Sent the corrected email.')
        self.assertEqual(self.receipts(key), ['global'])

    def test_an_unknown_action_is_not_found_for_a_dashboard_caller(self):
        result = self.call('actions_withdraw', {'action_id': str(uuid4())}, replace(self.owner_ctx, source='dashboard'),
                           expected_revision=1)
        self.refused(result, 'not_found', 'Action does not exist')


if __name__ == '__main__':
    unittest.main()

class ActionSearchTests(Harness):
    def seed(self, count, *, text='Sent Edwin an email', target='edwin@example.com', project=None):
        from datetime import datetime, timedelta, timezone
        ids = [str(uuid4()) for _ in range(count)]
        with self.db.transaction() as uow:
            existing = uow.connection.execute('SELECT count(*) FROM action_logs').fetchone()[0]
            for n, action_id in enumerate(ids):
                stamp = (datetime(2026, 1, 1, tzinfo=timezone.utc) + timedelta(seconds=existing + n)).isoformat().replace('+00:00', 'Z')
                uow.repository('action_logs', project_id=None).insert(dict(
                    id=action_id, category='project-operational' if project else 'global-operational', action_text=text, performed_by=self.agent,
                    recorded_by=self.agent, origin='agent', occurred_at=stamp, occurred_date=stamp[:10],
                    refs_json={'recipient': target}, created_at=stamp, updated_at=stamp))
                if project:
                    uow.connection.execute('INSERT INTO action_projects (action_id, project_id, created_at) VALUES (?, ?, ?)',
                                           (action_id, project, stamp))
        return ids

    def listed(self, **args):
        result = self.call('actions_list', args)
        self.assertEqual(result.status, 'ok', result.to_dict())
        return plain(result.data)

    def test_query_and_target(self):
        wanted = self.seed(1)[0]
        self.seed(1, text='Sent another message', target='other')
        self.assertEqual([row['action_id'] for row in self.listed(query='EDWIN email')['actions']], [wanted])
        self.assertEqual([row['action_id'] for row in self.listed(target='edwin@example.com')['actions']], [wanted])
        self.assertEqual(self.listed(target='edwin')['actions'], [])

    def test_the_window_bounds_a_search_that_finds_something_and_never_one_that_finds_nothing(self):
        old = self.seed(1, text='Needle and thread')[0]
        new = self.seed(1, text='Needle in an email')[0]
        self.seed(2, text='Other message')
        with patch('qorqut_operations.actions.operations.SEARCH_WINDOW', 3):
            first = self.listed(query='needle')
            self.assertEqual([row['action_id'] for row in first['actions']], [new])
            self.assertTrue(first['search_capped'])
            older = self.listed(query='needle', search_cursor=first['search_cursor'])
            self.assertEqual([row['action_id'] for row in older['actions']], [old])
            self.assertFalse(older['search_capped'])
            self.assertEqual([row['action_id'] for row in self.listed(query='thread')['actions']], [old])

    def test_a_search_that_finds_nothing_says_what_is_near_and_what_it_left_out(self):
        sent = self.seed(1, text='Sent Çağla the draft', project=self.alpha)[0]
        self.seed(1, text='Sent Çağla the secret', project=self.gamma)
        self.assertEqual([row['action_id'] for row in self.listed(query='ÇAĞLA')['actions']], [sent])
        place = {'id': sent, 'title': 'Sent Çağla the draft', 'projects': [{'id': self.alpha, 'name': 'Alpha'}]}
        for filters in ({}, {'project': self.beta}, {'since': '2026-06-01'}):
            nothing = self.listed(query='Cagla', **filters)
            self.assertEqual([(word['written'], word['in']) for word in nothing['near_spellings']['words']], [('Çağla', [place])])
            self.assertNotIn('left_out', nothing)
        search = {'query': 'çağla', 'since': '2026-06-01', 'project': self.beta}
        nothing = self.listed(**search)
        self.assertNotIn('near_spellings', nothing)
        entry, = nothing['left_out']
        self.assertEqual((entry['matches'], entry['with'], entry['without'], entry['in']),
                         (1, {'since': '2026-01-01'}, ['project'], [place]))
        del search['project']
        self.assertEqual([row['action_id'] for row in self.listed(**{**search, **entry['with']})['actions']], [sent])
