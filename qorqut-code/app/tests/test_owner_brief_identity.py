"""Ordinary input collisions and old receipts preserve historical brief privacy."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import hashlib
import json
from threading import Event
import unittest
from unittest.mock import patch

from qorqut.domains.tasks.relocation import HostRelocation
from qorqut_operations.contracts import InvocationOptions, OperationResult, canonical_bytes, canonical_hash, new_id
from qorqut_operations.storage.receipts import IdempotencyReceipts
from qorqut_operations.tasks.relocation import TaskRelocation
import test_owner_brief_visibility as visibility
import test_research_spec_request as research


class BriefIdentity:
    agent = research.ResearchSpecRequestTests.agent
    payload = research.ResearchSpecRequestTests.payload
    historical = research.ResearchSpecRequestTests.historical
    ok = research.ResearchSpecRequestTests.ok
    count = research.ResearchSpecRequestTests.count
    call = visibility.BriefReaders.call
    answer = visibility.BriefReaders.answer
    configure = visibility.BriefReaders.configure
    rotate = visibility.BriefReaders.rotate
    assert_private = visibility.BriefReaders.assert_private

    def setUp(self):
        research.ResearchSpecRequestTests.setUp(self)
        self.project_id = self.project if self.scoped else None
        if self.scoped:
            self.source = {'type': 'task', 'id': 'project-work', 'project_id': self.project}
        self.args = self.payload(scope='project' if self.scoped else 'global')
        self.saved = self.historical(self.args)
        self.brief = self.saved['signoff']
        self.assertEqual(self.brief['review_project_id'], self.project_id)
        self.ordinary = {'request_key': self.brief['request_key'], 'form': self.brief['input']}

    def input_create(self, actor, nonce=None, **changes):
        return self.call(actor, 'signoffs_input_create', nonce, **{**self.ordinary, **changes})

    def denied(self, result, code='not_found', *extra):
        self.assert_private(result.to_dict(), self.saved['link']['id'], self.brief['request_key'], *extra)
        self.assertIsNone(result.data)
        self.assertEqual(result.error['code'], code)
        if code == 'request_conflict':
            self.assertEqual(result.error['message'], 'This request key belongs to an earlier Signoff.')

    def effects(self):
        with self.db.read() as uow:
            return {table: uow.connection.execute(f'SELECT * FROM {table} ORDER BY rowid').fetchall()
                    for table in ('signoffs', 'signoff_source_links', 'signoff_attention', 'signoff_notifications',
                                  'signoff_submissions', 'signoff_notes', 'inbox_events')}

    def unlink(self):
        link = self.saved['link']
        self.ok(self.call(self.ctx, 'signoffs_source_unlink', source=self.source, signoff_id=self.brief['id'],
                          link_id=link['id'], expected_link_revision=link['revision']))

    def historical_input(self, brief):
        # A pre-fix ordinary create could return a pending brief in its saved receipt.
        name, nonce = 'signoffs_input_create', new_id()
        namespace = 'project:' + self.project_id if self.scoped else 'global'
        args = {'request_key': brief['request_key'], 'form': brief['input']}
        if not self.scoped:
            args['scope'] = 'global'
        options = InvocationOptions(project_id=self.project_id, idempotency_key=nonce)
        digest = self.app._input_hash(self.registry.get(name), args, options, self.project_id, self.project_id)
        with self.db.transaction() as uow:
            IdempotencyReceipts(uow).save(self.coordinator.principal_id, namespace, name, nonce, digest,
                                         OperationResult.ok({'signoff': brief}))
        return nonce

    def test_ordinary_input_cannot_reuse_a_private_brief_but_its_old_receipt_remains_readable(self):
        nonce = self.historical_input(self.brief)
        before = self.effects()
        receipts = self.count('idempotency_receipts')
        for authorized in (True, False):
            self.configure(self.coordinator if authorized else None)
            with self.subTest(authorized=authorized):
                expected = 'request_conflict' if authorized else 'not_found'
                self.denied(self.input_create(self.coordinator), expected)
                self.denied(self.input_create(self.coordinator, form=self.form), expected)
                self.denied(self.input_create(self.coordinator, source=self.source, attention={'notify': False}), expected)
                replay = self.input_create(self.coordinator, nonce)
                if authorized:
                    self.assertEqual(self.ok(replay)['signoff'], self.brief)
                else:
                    self.denied(replay)
        self.assertEqual(self.count('idempotency_receipts'), receipts)
        self.assertEqual(self.effects(), before)

    def test_answered_and_cancelled_history_still_reject_collisions(self):
        self.answer(self.brief)
        self.denied(self.input_create(self.coordinator), 'request_conflict')
        cancelled = self.historical(self.payload(scope=self.args['scope'], request_key='cancelled'))['signoff']
        self.ok(self.call(self.coordinator, 'signoffs_input_cancel', signoff_id=cancelled['id']))
        self.denied(self.input_create(self.coordinator, request_key=cancelled['request_key']), 'request_conflict',
                    cancelled['id'], cancelled['request_key'])

    def test_source_less_receipt_checks_the_original_task_after_unlink(self):
        nonce = self.historical_input(self.brief)
        self.unlink()
        before = self.effects()
        for name in ('tasks_comment', 'signoffs_get'):
            with self.subTest(denied=name), patch.dict(self.policy.modes, {name: 'deny'}):
                self.denied(self.input_create(self.coordinator, nonce))
                self.denied(self.input_create(self.coordinator))
        self.assertEqual(self.ok(self.input_create(self.coordinator, nonce))['signoff'], self.brief)
        self.assertEqual(self.effects(), before)

    def test_plain_keys_and_ordinary_receipts_are_unaffected(self):
        nonce = new_id()
        args = {'request_key': self.args['request_key'],
                'form': {**self.form, 'explanation': 'Please prepare a brief written guide.'}, 'source': self.source}
        normal = self.ok(self.input_create(self.coordinator, nonce, **args))
        self.assertNotEqual(normal['signoff']['id'], self.brief['id'])
        self.configure(None)
        # The request exists by now: a new call for it changes no alert, so it says nothing about one.
        self.assertEqual(self.ok(self.input_create(self.coordinator, **args)),
                         {key: value for key, value in normal.items() if key != 'notification'})
        self.policy.modes['signoffs_get'] = 'deny'
        self.assertEqual(self.ok(self.input_create(self.coordinator, nonce, **args)), normal)
        self.assertEqual(self.count('signoffs'), 2)

    def test_unverifiable_original_binding_conceals_collision_and_saved_receipt(self):
        cases = ('digest', 'source', 'operation', 'proposer', 'key')
        for name in cases:
            with self.subTest(binding=name):
                with self.db.transaction() as uow:
                    repo = uow.repository('signoffs', project_id=self.project_id)
                    row = repo.get(self.brief['id'])
                    plan = json.loads(row['change_set'])
                    request = new_id()
                    key = 'brief:' + canonical_hash([self.source['id'], request])
                    plan['arguments']['request_key'] = request
                    if name == 'source':
                        del plan['arguments']['source']
                    elif name == 'operation':
                        plan['operation_name'] = 'signoffs_input_create'
                    elif name == 'proposer':
                        plan['principal_id'] = self.owner
                    elif name == 'key':
                        plan['arguments']['request_key'] = 'different'
                    raw = canonical_bytes(plan)
                    digest = '0' * 64 if name == 'digest' else hashlib.sha256(raw).hexdigest()
                    legacy = repo.insert({**row, 'id': new_id(), 'request_key': key, 'change_set': raw,
                        'payload_hash': digest, 'legacy_evidence_json': {'old': True},
                        'updated_sequence': uow.next_sequence('signoffs')})
                    self.signoffs.sources.link(self.coordinator, legacy['id'], self.source, uow)
                view = self.ok(self.call(self.ctx, 'signoffs_get', signoff_id=legacy['id']))['signoff']
                nonce = self.historical_input(view)
                before = self.effects()
                self.denied(self.input_create(self.coordinator, request_key=key), 'not_found', legacy['id'], key)
                self.denied(self.input_create(self.coordinator, nonce, request_key=key), 'not_found', legacy['id'], key)
                self.assertEqual(self.effects(), before)


class ProjectBriefIdentity(BriefIdentity, unittest.TestCase):
    scoped = True


class GlobalBriefIdentity(BriefIdentity, unittest.TestCase):
    scoped = False

    def test_real_move_checks_both_scopes_even_after_rotation(self):
        nonce = self.historical_input(self.brief)
        self.answer(self.brief)
        engine = TaskRelocation(self.tasks, [HostRelocation(self.app)])
        with self.db.read() as uow:
            inspected = engine.inspect(self.ctx, uow, None, self.project, ['work'])
        self.assertFalse(inspected.blockers)
        with self.db.transaction() as uow:
            engine.apply(self.ctx, uow, None, self.project, ['work'], inspected.fingerprint(self.owner),
                         move_id=new_id(), at=self.signoffs.clock())
        before = self.effects()
        self.assertEqual(before['signoff_source_links'][0]['source_project_id'], self.project)
        self.denied(self.input_create(self.coordinator), 'request_conflict')
        self.assertEqual(self.ok(self.input_create(self.coordinator, nonce))['signoff'], self.brief)
        outside = replace(self.coordinator, allowed_project_ids=frozenset())
        self.denied(self.input_create(outside, nonce))
        self.denied(self.input_create(outside))
        successor = self.rotate()
        self.denied(self.input_create(successor))
        self.assertEqual(self.effects(), before)
        task = self.ok(self.app.invoke(self.ctx, 'tasks_get', {'task_id': 'work'}, {'project_id': self.project}))['task']
        self.assertFalse(task['input_needed'])
        old = self.ok(self.call(self.ctx, 'signoffs_get', signoff_id=self.brief['id']))['signoff']
        self.assertEqual(old['decision']['notes'], visibility.ANSWER)

    def test_inaccessible_original_precedes_visible_duplicate_but_receipts_remain_individual(self):
        nonce = self.historical_input(self.brief)
        former = self.agent('session')
        with self.db.transaction() as uow:
            repo = uow.repository('signoffs', project_id=None)
            row = repo.get(self.brief['id'])
            raw = b'{}'
            original = repo.insert({**row, 'id': '00000000-0000-4000-8000-000000000000',
                'proposer_principal_id': former.principal_id, 'proposer_agent_id': former.principal_id,
                'legacy_evidence_json': {'legacy': True}, 'change_set': raw,
                'payload_hash': hashlib.sha256(raw).hexdigest(), 'updated_sequence': uow.next_sequence('signoffs')})
        before = self.effects()
        self.denied(self.input_create(self.coordinator), 'not_found', original['id'])
        self.assertEqual(self.ok(self.input_create(self.coordinator, nonce))['signoff'], self.brief)
        old = self.ok(self.call(self.ctx, 'signoffs_get', signoff_id=original['id']))['signoff']
        self.assertEqual(old['input'], self.brief['input'])
        self.assertEqual(self.effects(), before)

    def test_ordinary_create_prepared_before_historical_row_cannot_reopen_it(self):
        args = self.payload(request_key=new_id())
        key = 'brief:' + canonical_hash([self.source['id'], args['request_key']])
        begin = self.db.transaction
        ready, resume = Event(), Event()

        def wait_for_winner(*a, **kw):
            ready.set()
            self.assertTrue(resume.wait(20))
            return begin(*a, **kw)

        with ThreadPoolExecutor(max_workers=1) as pool:
            try:
                with patch.object(self.db, 'transaction', wait_for_winner):
                    delayed = pool.submit(self.input_create, self.coordinator, request_key=key, form=self.form)
                    self.assertTrue(ready.wait(20))
                winner = self.historical(args)['signoff']
                self.answer(winner)
                before = self.effects()
            finally:
                resume.set()
            result = delayed.result()
        self.denied(result, 'request_conflict', winner['id'], key)
        self.assertEqual(self.effects(), before)
