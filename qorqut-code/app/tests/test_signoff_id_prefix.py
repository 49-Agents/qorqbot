"""Readable Signoffs can be named by a unique UUID prefix."""
from unittest.mock import patch
from dataclasses import replace
import unittest
from uuid import uuid4

from qorqut_operations.records import public_ids

import test_signoff_scope_lookup as fixture
from test_task_project_lookup import Delegation


class SignoffIdPrefixes(unittest.TestCase):
    setUp = fixture.Harness.setUp
    call = fixture.Harness.call
    ask = fixture.Harness.ask

    def named(self, identity, project, title):
        with patch('qorqut_operations.signoffs.inputs.new_id', return_value=identity):
            return self.ask(project, key=title, title=title, ctx=self.owner_ctx if project == self.gamma else None)

    def named_global(self, identity, title):
        with patch('qorqut_operations.signoffs.inputs.new_id', return_value=identity):
            return self.ask(None, key=title, title=title, ctx=self.owner_ctx)

    def test_unique_prefix_reads_and_cancels_case_insensitively(self):
        signoff = self.named('a1b2c3d4-1111-4111-8111-111111111111', self.alpha, 'First question')
        result = self.call('signoffs_get', {'signoff_id': 'A1B2C3D4'})
        self.assertEqual(result.status, 'ok', result.to_dict())
        self.assertEqual(result.data['signoff']['id'], signoff['id'])
        key = str(uuid4())
        result = self.call('signoffs_input_cancel', {'signoff_id': 'A1B2C3D4'}, idempotency_key=key)
        self.assertEqual(result.status, 'ok', result.to_dict())
        self.assertEqual(result.data['signoff']['id'], signoff['id'])
        replay = self.call('signoffs_input_cancel', {'signoff_id': signoff['id']}, project_id=self.alpha,
                           idempotency_key=key)
        self.assertEqual(replay.status, 'ok', replay.to_dict())

    def test_eight_character_short_ids_name_a_project_or_a_global_signoff(self):
        project_signoff = self.named('1b2c3d4e-1111-4111-8111-111111111111', self.alpha, 'Project question')
        global_signoff = self.named_global('f0e1d2c3-1111-4111-8111-111111111111', 'Global question')
        for short_id, expected in (('1b2c3d4e', project_signoff), ('F0E1D2C3', global_signoff)):
            with self.subTest(short_id=short_id):
                result = self.call('signoffs_get', {'signoff_id': short_id})
                self.assertEqual(result.status, 'ok', result.to_dict())
                self.assertEqual(result.data['signoff']['id'], expected['id'])

    def test_a_public_id_names_the_signoff_it_was_drawn_for(self):
        signoff = self.named('d0c1b2a3-1111-4111-8111-111111111111', self.alpha, 'Public question')
        with self.db.transaction() as uow:
            public_ids.register(uow.connection, 'record', signoff['id'], 'abc234')
        result = self.call('signoffs_get', {'signoff_id': 'abc234'})
        self.assertEqual(result.status, 'ok', result.to_dict())
        self.assertEqual(result.data['signoff']['id'], signoff['id'])

    def test_prefix_uses_the_calling_operations_visibility(self):
        signoff = self.named('b1b2c3d4-1111-4111-8111-111111111111', self.alpha, 'My question')
        self.policy.modes[(self.agent, self.alpha, 'signoffs_get')] = 'deny'
        cancelled = self.call('signoffs_input_cancel', {'signoff_id': signoff['id'][:8]}, project_id=self.alpha)
        self.assertEqual(cancelled.status, 'ok', cancelled.to_dict())

    def test_ambiguous_prefix_lists_reachable_matches_with_titles(self):
        first = self.named('abcdef12-1111-4111-8111-111111111111', self.alpha, 'First question')
        second = self.named('abcdef34-2222-4222-8222-222222222222', self.beta, 'Second question')
        hidden = self.named('abcdef56-3333-4333-8333-333333333333', self.gamma, 'Hidden question',)
        result = self.call('signoffs_get', {'signoff_id': 'abcdef'})
        self.assertEqual(result.error['code'], 'ambiguous_id', result.to_dict())
        shown = str(result.error)
        for item in (first, second):
            self.assertIn(item['id'], shown)
            self.assertIn(item['title'], shown)
        self.assertNotIn(hidden['id'], shown)
        self.assertNotIn('Hidden question', shown)
        chosen = self.call('signoffs_get', {'signoff_id': 'abcdef'}, project_id=self.alpha)
        self.assertEqual(chosen.status, 'ok', chosen.to_dict())
        self.assertEqual(chosen.data['signoff']['id'], first['id'])

    def test_unknown_prefix_lists_recent_reachable_signoffs(self):
        visible = self.named('12345678-1111-4111-8111-111111111111', self.alpha, 'Visible question')
        hidden = self.named('12345679-3333-4333-8333-333333333333', self.gamma, 'Secret question')
        result = self.call('signoffs_get', {'signoff_id': 'fedcba'})
        self.assertEqual(result.error['code'], 'not_found', result.to_dict())
        self.assertIn(visible['id'], str(result.error))
        self.assertIn('Visible question', str(result.error))
        self.assertNotIn(hidden['id'], str(result.error))
        self.assertNotIn('Secret question', str(result.error))

    def test_options_are_limited_to_ten_and_invalid_prefixes_are_rejected(self):
        for index in range(12):
            self.named(f'aaaabc{index:02x}-1111-4111-8111-111111111111', self.alpha, f'Question {index}')
        for prefix, code in (('aaaabc', 'ambiguous_id'), ('fedcba', 'not_found')):
            result = self.call('signoffs_get', {'signoff_id': prefix})
            self.assertEqual(result.error['code'], code, result.to_dict())
            options = result.error['details']['options']
            self.assertEqual(len(options), 10)
            self.assertTrue(all(' — Question ' in option for option in options))
            self.assertTrue(options[0].endswith('Question 11'))
            self.assertTrue(options[-1].endswith('Question 2'))
        # A value that is neither a stored id nor a 6+ hex prefix is not a prefix: the operation's own not_found.
        for prefix in ('aaaab', 'aaaa-1', 'not-a-uuid'):
            self.assertEqual(self.call('signoffs_get', {'signoff_id': prefix}).error['code'], 'not_found')

    def test_lookup_checks_only_matching_ids_and_stops_recent_options_at_ten(self):
        for index in range(20):
            self.named(f'0000aa{index:02x}-1111-4111-8111-111111111111', self.alpha, f'Other {index}')
        target = self.named('abcd1234-1111-4111-8111-111111111111', self.alpha, 'Target')
        with patch.object(self.app, 'authorize', wraps=self.app.authorize) as authorize:
            result = self.call('signoffs_get', {'signoff_id': 'abcd1234'})
        self.assertEqual(result.status, 'ok', result.to_dict())
        self.assertEqual(result.data['signoff']['id'], target['id'])
        self.assertLessEqual(authorize.call_count, 5)
        with patch.object(self.app, 'authorize', wraps=self.app.authorize) as authorize:
            missing = self.call('signoffs_get', {'signoff_id': 'fedcba'})
        self.assertEqual(len(missing.error['details']['options']), 10)
        self.assertLessEqual(authorize.call_count, 11)

    def test_a_bound_worker_searches_only_assigned_signoffs(self):
        allowed = self.named('aabbcc11-1111-4111-8111-111111111111', self.alpha, 'Allowed')
        hidden = self.named('aabbcc22-2222-4222-8222-222222222222', self.alpha, 'Unassigned')
        delegation = Delegation(self.agent, self.alpha, ('signoffs_get',), ())
        worker = fixture.SignoffScopeLookupTests.worker(self, delegation)
        delegation.assignment_row['scope_json']['record_ids']['signoffs'] = {allowed['id']}
        result = self.call('signoffs_get', {'signoff_id': 'aabbcc'}, ctx=worker)
        self.assertEqual(result.status, 'ok', result.to_dict())
        self.assertEqual(result.data['signoff']['id'], allowed['id'])
        missing = self.call('signoffs_get', {'signoff_id': 'fedcba'}, ctx=worker)
        self.assertNotIn(hidden['id'], str(missing.error))
        self.assertNotIn('Unassigned', str(missing.error))

    def test_owner_session_search_is_limited_to_its_project(self):
        own = self.named('babbcc11-1111-4111-8111-111111111111', self.alpha, 'Own project')
        hidden = self.named('babbcc22-2222-4222-8222-222222222222', self.beta, 'Other project')
        session = replace(self.owner_ctx, source='mcp', project_id=self.alpha, review_project_id=self.alpha,
                          allowed_project_ids=frozenset({self.alpha}), owner_session_project_id=self.alpha)
        result = self.call('signoffs_get', {'signoff_id': 'babbcc'}, ctx=session)
        self.assertEqual(result.status, 'ok', result.to_dict())
        self.assertEqual(result.data['signoff']['id'], own['id'])
        missing = self.call('signoffs_get', {'signoff_id': 'fedcba'}, ctx=session)
        self.assertNotIn(hidden['id'], str(missing.error))
        self.assertNotIn('Other project', str(missing.error))
