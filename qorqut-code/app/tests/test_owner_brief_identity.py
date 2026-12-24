"""A private brief keeps its task and key through changes in authorship, scope and pending state."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import hashlib
from threading import Event
import unittest
from unittest.mock import patch

from qorqut.domains.tasks.relocation import HostRelocation
from qorqut.signoffs.ports import PrivateSignoffVisibility
from qorqut_operations.contracts import ChangeSet, InvocationOptions, OperationResult, canonical_hash, new_id
from qorqut_operations.signoffs.owner_brief import form_for
from qorqut_operations.storage.receipts import IdempotencyReceipts
from qorqut_operations.storage.repositories import Repository
from qorqut_operations.tasks.relocation import TaskRelocation
import test_owner_brief_visibility as visibility
import test_research_spec_request as research


class BriefIdentity:
    agent = research.ResearchSpecRequestTests.agent
    payload = research.ResearchSpecRequestTests.payload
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
        self.nonce = new_id()
        self.saved = self.ok(self.submit(self.coordinator, self.nonce))
        self.brief = self.saved['signoff']
        self.assertEqual(self.brief['review_project_id'], self.project_id)
        self.ordinary = {'request_key': self.brief['request_key'], 'form': self.brief['input']}

    def submit(self, actor, nonce=None, **changes):
        return self.call(actor, 'brief_submit', nonce, **{**self.args, **changes})

    def input_create(self, actor, nonce=None, **changes):
        return self.call(actor, 'signoffs_input_create', nonce, **{**self.ordinary, **changes})

    def denied(self, result, code='not_found', *extra):
        self.assert_private(result.to_dict(), self.saved['link']['id'], self.brief['request_key'], *extra)
        self.assertIsNone(result.data)
        self.assertEqual(result.error['code'], code)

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
        # A pre-fix ordinary call with no source returned this pending brief. Save the actual old reply shape.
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

    def conflict(self, brief, **changes):
        before, receipts = self.effects(), self.count('idempotency_receipts')
        result = self.submit(self.coordinator, **changes)
        self.assertEqual(result.status, 'error')
        self.denied(result, 'request_conflict', brief['id'], brief['request_key'])
        self.assertEqual(self.count('idempotency_receipts'), receipts)
        self.assertEqual(self.effects(), before)

    def compare_evidence(self, original, changed, *, same_form=True):
        args = {**self.args, 'request_key': new_id(), **original}
        brief = self.ok(self.submit(self.coordinator, **args))['signoff']
        retry = {**args, **changed}
        self.assertEqual(brief['input'] == form_for(retry), same_form)
        self.conflict(brief, **retry)

    def test_source_boundaries_and_order_survive_identical_multiline_rendering(self):
        # Different evidence can render the same text; the stored arguments still tell them apart.
        source = self.args['sources'][0]
        left = {**source, 'reference': 'Guide · Appendix', 'location': 'page 1'}
        right = {**source, 'reference': 'Guide', 'location': 'Appendix · page 1'}
        self.compare_evidence({'sources': [left]}, {'sources': [right]})
        # The brief groups pointers by layer, so the submitted order is not visible in the text.
        operations = {**source, 'layer': 'operations', 'label': 'Task thread', 'reference': 'task:1'}
        self.compare_evidence({'sources': [operations, source]}, {'sources': [source, operations]})

    def test_missing_sources_keep_exact_strings_boundaries_and_order(self):
        gap = self.args['missing_sources'][0]
        for left, right in ((['A', 'B'], ['A\n- B']), (['A'], [' A\t']), (['A', 'A '], ['A ', 'A'])):
            with self.subTest(gaps=left):
                self.compare_evidence({'missing_sources': [gap, *left]}, {'missing_sources': [gap, *right]})

    def test_retry_normalizes_form_and_default_access_but_preserves_verbatim_excerpt(self):
        explicit = {**self.args['sources'][0], 'access': 'owner_must_attach'}
        self.assertEqual(self.ok(self.submit(self.coordinator, sources=[explicit]))['signoff'], self.brief)
        excerpt = '  first\n\n\tlast  '
        source = {**explicit, 'excerpt': excerpt}
        args = {**self.args, 'request_key': 'excerpt', 'sources': [source]}
        nonce = new_id()
        saved = self.ok(self.submit(self.coordinator, nonce, **args))
        brief = saved['signoff']
        self.answer(brief)
        before = self.effects()
        reordered = {k: v for k, v in reversed(source.items()) if k != 'access'}
        padded = {k: ' ' + args[k] + '\t' for k in ('title', 'owner_ask', 'summary', 'prompt')}
        retry = {**args, **padded, 'sources': [reordered]}
        current = self.ok(self.submit(self.coordinator, **retry))
        self.assertTrue(current['replayed'])
        self.assertEqual((current['signoff']['id'], current['signoff']['state']), (brief['id'], 'answered'))
        self.assertEqual(self.ok(self.submit(self.coordinator, nonce, **args)), saved)
        self.denied(self.submit(self.coordinator, nonce, **retry), 'idempotency_conflict')
        self.assertEqual(self.effects(), before)
        for change in ({'access': 'recipient_can_open'}, {'access': 'excerpt_in_brief'},
                       {'excerpt': excerpt[1:]}, {'excerpt': excerpt[:-1]}, {'excerpt': excerpt.replace('\n\n', '\n')}):
            with self.subTest(change=change):
                self.conflict(brief, request_key='excerpt', sources=[{**source, **change}])

    def historical_brief(self, args, encode, *, bad_digest=False):
        # Simulate old storage at insert time. The real dispatcher still binds the receipt to the full input.
        insert = Repository.insert

        def store(repo, values):
            if repo.table == 'signoffs':
                plan = ChangeSet.from_bytes(values['change_set'], expected_hash=values['payload_hash'])
                raw = encode(plan)
                digest = '0' * 64 if bad_digest else hashlib.sha256(raw).hexdigest()
                values = {**values, 'change_set': raw, 'payload_hash': digest, 'legacy_evidence_json': {'old': True}}
            return insert(repo, values)

        nonce = new_id()
        with patch.object(Repository, 'insert', store):
            return nonce, self.ok(self.submit(self.coordinator, nonce, **args))

    def test_original_encoding_with_structured_arguments_still_replays(self):
        args = {**self.args, 'request_key': 'older', 'sources': []}
        nonce, saved = self.historical_brief(args, lambda p: replace(p, encoding_version=1, review_scope=None).canonical)
        before = self.effects()
        self.assertEqual(self.ok(self.submit(self.coordinator, **args))['signoff'], saved['signoff'])
        self.assertEqual(self.ok(self.submit(self.coordinator, nonce, **args)), saved)
        self.assertEqual(self.effects(), before)
        gaps = args['missing_sources']
        self.conflict(saved['signoff'], **{**args, 'missing_sources': [' ' + gaps[0], *gaps[1:]]})

    def test_legacy_receipt_remains_valid_without_structured_arguments_only_while_authorized(self):
        args = {**self.args, 'request_key': 'legacy'}
        nonce, saved = self.historical_brief(args, lambda p: replace(p, arguments={}).canonical)
        brief = saved['signoff']
        before, receipts = self.effects(), self.count('idempotency_receipts')
        for actor in (self.ctx, self.coordinator):
            self.assertEqual(self.ok(self.call(actor, 'signoffs_get', signoff_id=brief['id']))['signoff'], brief)
        self.assertEqual(self.ok(self.submit(self.coordinator, nonce, **args)), saved)
        changed = {**args, 'missing_sources': [args['missing_sources'][0] + ' ']}
        self.denied(self.submit(self.coordinator, nonce, **changed), 'idempotency_conflict')
        self.conflict(brief, **args)
        with patch.dict(self.policy.modes, {'signoffs_get': 'deny'}):
            for key in (nonce, new_id()):
                self.denied(self.submit(self.coordinator, key, **args), 'not_found', brief['id'])
        successor = self.rotate()
        self.denied(self.submit(successor, **args), 'not_found', brief['id'])
        self.denied(self.submit(self.coordinator, nonce, **args), 'forbidden', brief['id'])
        self.assertEqual(self.ok(self.call(self.ctx, 'signoffs_get', signoff_id=brief['id']))['signoff'], brief)
        self.assertEqual(self.count('idempotency_receipts'), receipts)
        self.assertEqual(self.effects(), before)

    def test_unverifiable_evidence_conflicts_on_a_fresh_nonce(self):
        def omit(plan, *keys):
            return replace(plan, arguments={k: v for k, v in plan.arguments.items() if k not in keys}).canonical

        cases = {
            'digest': lambda p: p.canonical,
            'no-plan': lambda p: b'{}',
            'scalar': lambda p: b'null',
            'no-binding': lambda p: omit(p, 'source', 'request_key'),
            'operation': lambda p: replace(p, operation_name='signoffs_input_create').canonical,
            'proposer': lambda p: replace(p, principal_id=self.owner).canonical,
            'task': lambda p: replace(p, arguments={**p.arguments, 'source': {**self.source, 'id': 'other'}}).canonical,
            'key': lambda p: replace(p, arguments={**p.arguments, 'request_key': 'different'}).canonical,
            'no-gaps': lambda p: omit(p, 'missing_sources'),
            'no-sources': lambda p: omit(p, 'sources'),
            'bad-list': lambda p: replace(p, arguments={**p.arguments, 'sources': {}}).canonical,
            'bad-source': lambda p: replace(p, arguments={**p.arguments, 'sources': [None]}).canonical,
            'bad-gaps': lambda p: replace(p, arguments={**p.arguments, 'missing_sources': 'A'}).canonical,
        }
        for key, encode in cases.items():
            with self.subTest(case=key):
                args = {**self.args, 'request_key': key}
                if key == 'no-gaps':
                    # Without gaps the brief needs a pointer in each layer.
                    operations = {**args['sources'][0], 'layer': 'operations', 'reference': 'task:1'}
                    args.update(missing_sources=[], sources=[*args['sources'], operations])
                if key in ('no-sources', 'bad-list'):
                    args['sources'] = []
                nonce, saved = self.historical_brief(args, encode, bad_digest=key == 'digest')
                self.assertEqual(self.ok(self.submit(self.coordinator, nonce, **args)), saved)
                self.conflict(saved['signoff'], **args)

    def test_answer_then_rotate_protects_the_original_and_allows_a_distinct_key(self):
        self.signoffs.clock = lambda: '2026-11-12T15:00:00.000000Z'
        self.signoffs.notifications.tick()
        self.assertEqual(self.count('signoff_notifications'), 1)
        self.answer(self.brief)
        answered = self.ok(self.submit(self.coordinator))['signoff']
        self.assertEqual(answered['decision']['notes'], visibility.ANSWER)
        self.assertEqual(self.ok(self.submit(self.coordinator, self.nonce)), self.saved)
        successor = self.rotate()
        before = self.effects()
        for changes in ({}, {'prompt': 'A different objective'}):
            self.denied(self.submit(successor, **changes))
            self.denied(self.submit(self.coordinator, **changes), 'forbidden')
        self.denied(self.submit(self.coordinator, self.nonce), 'forbidden')
        self.denied(self.input_create(successor))
        self.denied(self.input_create(self.coordinator))
        self.signoffs.notifications.tick()
        self.assertEqual(self.effects(), before)
        self.assertFalse(self.ok(self.call(self.ctx, 'tasks_get', task_id=self.source['id']))['task']['input_needed'])
        self.assertEqual(self.ok(self.call(self.ctx, 'signoffs_get', signoff_id=self.brief['id']))['signoff'], answered)
        fresh = self.ok(self.submit(successor, request_key='new-decision'))['signoff']
        self.assertNotEqual(fresh['id'], self.brief['id'])

    def test_no_match_or_conflict_without_current_task_and_signoff_access(self):
        before = self.effects()
        for name in ('tasks_comment', 'signoffs_get', 'host'):
            with self.subTest(denied=name):
                self.policy.modes.clear()
                if name == 'host':
                    narrowing = PrivateSignoffVisibility({'brief_submit': lambda *_: False})
                    self.signoffs.ports = replace(self.signoffs.ports, narrowing=narrowing)
                else:
                    self.policy.modes[name] = 'deny'
                code = 'policy_denied' if name == 'tasks_comment' else 'not_found'
                self.denied(self.submit(self.coordinator, self.nonce), code)
                self.denied(self.submit(self.coordinator), code)
                self.denied(self.submit(self.coordinator, summary='Another summary'), code)
        self.assertEqual(self.effects(), before)

    def test_cancelled_and_unlinked_brief_stays_closed(self):
        self.unlink()
        self.ok(self.call(self.coordinator, 'signoffs_input_cancel', signoff_id=self.brief['id']))
        before = self.effects()
        self.assertEqual(self.ok(self.submit(self.coordinator))['signoff']['state'], 'cancelled')
        self.assertEqual(self.ok(self.submit(self.coordinator, self.nonce)), self.saved)
        self.denied(self.submit(self.coordinator, prompt='Other'), 'request_conflict')
        self.denied(self.input_create(self.coordinator), 'request_conflict')
        self.denied(self.submit(self.rotate()))
        self.assertEqual(self.effects(), before)
        self.assertEqual(self.count('signoff_source_links'), 0)

    def test_ordinary_input_cannot_reuse_or_update_a_private_brief(self):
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
        args = {'request_key': self.args['request_key'], 'form': self.form, 'source': self.source}
        normal = self.ok(self.input_create(self.coordinator, nonce, **args))
        self.assertNotEqual(normal['signoff']['id'], self.brief['id'])
        self.configure(None)
        self.assertEqual(self.ok(self.input_create(self.coordinator, **args)), normal)
        self.policy.modes['signoffs_get'] = 'deny'
        self.assertEqual(self.ok(self.input_create(self.coordinator, nonce, **args)), normal)
        self.assertEqual(self.count('signoffs'), 2)


class ProjectBriefIdentity(BriefIdentity, unittest.TestCase):
    scoped = True


class GlobalBriefIdentity(BriefIdentity, unittest.TestCase):
    scoped = False

    def test_same_plain_key_on_another_task_is_independent(self):
        with self.db.transaction() as uow:
            uow.repository('tasks', project_id=None).insert(
                {'id': 'other', 'title': 'Other work', 'status': 'working', 'created_by': self.owner})
        other = self.ok(self.submit(self.coordinator, source={**self.source, 'id': 'other'}))['signoff']
        self.assertNotEqual(other['request_key'], self.brief['request_key'])
        self.assertEqual(self.count('signoff_source_links'), 2)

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
        source = {**self.source, 'project_id': self.project}
        before = self.effects()
        self.assertEqual(before['signoff_source_links'][0]['source_project_id'], self.project)
        self.denied(self.input_create(self.coordinator), 'request_conflict')
        self.assertEqual(self.ok(self.input_create(self.coordinator, nonce))['signoff'], self.brief)
        outside = replace(self.coordinator, allowed_project_ids=frozenset())
        self.denied(self.input_create(outside, nonce))
        for actor, code in ((self.coordinator, 'request_conflict'),
                            (replace(self.coordinator, global_capabilities=frozenset()), 'not_found')):
            self.denied(self.app.invoke(actor, 'brief_submit', self.payload(scope='project', source=source),
                                        {'project_id': self.project, 'idempotency_key': new_id()}), code)
        successor = self.rotate()
        for name, args in (('brief_submit', self.payload(scope='project', source=source)),
                           ('signoffs_input_create', {**self.ordinary, 'source': source})):
            self.denied(self.app.invoke(successor, name, args, {'project_id': self.project, 'idempotency_key': new_id()}))
        self.assertEqual(self.effects(), before)
        task = self.ok(self.app.invoke(self.ctx, 'tasks_get', {'task_id': 'work'}, {'project_id': self.project}))['task']
        self.assertFalse(task['input_needed'])
        old = self.ok(self.call(self.ctx, 'signoffs_get', signoff_id=self.brief['id']))['signoff']
        self.assertEqual(old['decision']['notes'], visibility.ANSWER)

    def test_legacy_original_precedes_a_visible_duplicate_but_keeps_individual_receipts(self):
        former = self.agent('global-worker')
        with self.db.transaction() as uow:
            repo = uow.repository('signoffs', project_id=None)
            row = repo.get(self.brief['id'])
            raw = b'{}'
            # The older store has two issuers at the same timestamp. The original sorts first by id.
            original = repo.insert({**row, 'id': '00000000-0000-4000-8000-000000000000',
                'proposer_principal_id': former.principal_id, 'proposer_agent_id': former.principal_id,
                'legacy_evidence_json': {'legacy': True}, 'change_set': raw,
                'payload_hash': hashlib.sha256(raw).hexdigest(), 'updated_sequence': uow.next_sequence('signoffs')})
        before = self.effects()
        self.denied(self.submit(self.coordinator), 'not_found', original['id'])
        self.denied(self.input_create(self.coordinator), 'not_found', original['id'])
        self.assertEqual(self.ok(self.submit(self.coordinator, self.nonce)), self.saved)
        old = self.ok(self.call(self.ctx, 'signoffs_get', signoff_id=original['id']))['signoff']
        self.assertEqual(old['input'], self.brief['input'])
        self.assertEqual(self.effects(), before)

    def test_unverifiable_historical_input_cannot_rely_on_a_mutable_link(self):
        with self.db.transaction() as uow:
            repo = uow.repository('signoffs', project_id=None)
            row = repo.get(self.brief['id'])
            raw = b'{}'
            legacy = repo.insert({**row, 'id': new_id(), 'request_key': 'brief:' + canonical_hash(['work', 'old']),
                'change_set': raw, 'payload_hash': hashlib.sha256(raw).hexdigest(), 'legacy_evidence_json': {'old': True},
                'updated_sequence': uow.next_sequence('signoffs')})
            self.signoffs.sources.link(self.coordinator, legacy['id'], self.source, uow)
        view = self.ok(self.call(self.ctx, 'signoffs_get', signoff_id=legacy['id']))['signoff']
        nonce = self.historical_input(view)
        before = self.effects()
        self.denied(self.input_create(self.coordinator, nonce, request_key=legacy['request_key']), 'not_found', legacy['id'])
        self.assertEqual(self.effects(), before)


class ConcurrentBriefTests(unittest.TestCase):
    setUp = research.ResearchSpecRequestTests.setUp
    agent = research.ResearchSpecRequestTests.agent
    payload = research.ResearchSpecRequestTests.payload
    ok = research.ResearchSpecRequestTests.ok
    submit = research.ResearchSpecRequestTests.submit
    configure = visibility.BriefReaders.configure
    rotate = visibility.BriefReaders.rotate
    answer = visibility.BriefReaders.answer
    project_id = None
    effects = BriefIdentity.effects
    assert_private = visibility.BriefReaders.assert_private

    def race(self, submit_late, commit):
        # Two real application calls. Stop before opening the second writer's transaction, outside its read unit.
        begin = self.db.transaction
        ready, resume = Event(), Event()

        def wait_for_winner(*args, **kwargs):
            ready.set()
            self.assertTrue(resume.wait(20))
            return begin(*args, **kwargs)

        with ThreadPoolExecutor(max_workers=1) as pool:
            try:
                with patch.object(self.db, 'transaction', wait_for_winner):
                    delayed = pool.submit(submit_late)
                    self.assertTrue(ready.wait(20))
                commit()
                before = self.effects()
            finally:
                resume.set()
            result = delayed.result()
        self.assertEqual(self.effects(), before)
        self.assert_private(result.to_dict())
        self.assertIsNone(result.data)
        return result

    def check_race(self, answered):
        for changed in (False, True):
            with self.subTest(changed=changed):
                nonce = new_id()
                other = replace(self.coordinator, request_id=new_id())
                args = self.payload(request_key=new_id())
                body = {**args, 'summary': 'Revised'} if changed else args

                def commit():
                    self.brief = self.ok(self.submit(args))['signoff']
                    if answered:
                        self.answer(self.brief)

                late = self.race(lambda: self.submit(body, other, transport_key=nonce), commit)
                self.assertEqual(late.error['code'], 'revision_conflict')
                self.assertIs(late.to_dict()['error']['retryable'], False)
                before = self.effects()
                for key in (nonce, new_id()):
                    retry = self.submit(body, other, transport_key=key)
                    if changed:
                        self.assertEqual(retry.error['code'], 'request_conflict')
                        self.assert_private(retry.to_dict())
                    else:
                        saved = self.ok(retry)['signoff']
                        self.assertEqual(saved['id'], self.brief['id'])
                        self.assertEqual(saved['state'], 'answered' if answered else 'pending')
                self.assertEqual(self.effects(), before)
                for table in ('signoffs', 'signoff_attention', 'signoff_source_links'):
                    self.assertEqual(len(before[table]), 2 if changed else 1)

    def test_winner_commits_first(self):
        self.check_race(False)

    def test_owner_answers_before_delayed_commit(self):
        self.check_race(True)

    def test_pending_replay_discloses_a_changed_revision_only_with_current_access(self):
        for revoked, code in ((None, 'revision_conflict'), ('signoffs_get', 'not_found'),
                              ('tasks_comment', 'policy_denied'), ('assignment', 'forbidden')):
            with self.subTest(revoked=revoked):
                self.policy.modes.clear()
                args = self.payload(request_key=new_id())
                self.brief = self.ok(self.submit(args))['signoff']

                def commit():
                    self.answer(self.brief)
                    if revoked == 'assignment':
                        self.configure(None)
                    elif revoked:
                        self.policy.modes[revoked] = 'deny'

                delayed = self.race(lambda: self.submit(args), commit)
                self.assertEqual(delayed.error['code'], code)
                if revoked:
                    self.assertNotIn('current_revision', delayed.error)
                else:
                    self.assertIs(delayed.error['retryable'], False)
                    self.assertEqual(delayed.error['current_revision'], self.brief['status_revision'] + 1)

    def test_coordinator_replaced_between_preparation_and_write(self):
        def commit():
            successor = self.rotate()
            self.brief = self.ok(self.submit(ctx=successor))['signoff']
            self.answer(self.brief)

        nonce = new_id()
        delayed = self.race(lambda: self.submit(transport_key=nonce), commit)
        for result in (delayed, self.submit(transport_key=nonce), self.submit()):
            self.assertEqual(result.error['code'], 'forbidden')
            self.assert_private(result.to_dict())

    def test_ordinary_create_prepared_before_the_brief_cannot_reopen_it(self):
        args = self.payload()
        key = 'brief:' + canonical_hash([self.source['id'], args['request_key']])

        def commit():
            self.brief = self.ok(self.submit(args))['signoff']
            self.answer(self.brief)

        late = self.race(lambda: self.app.invoke(self.coordinator, 'signoffs_input_create',
            {'scope': 'global', 'request_key': key, 'form': self.form}, {'idempotency_key': new_id()}), commit)
        self.assertEqual(late.error['code'], 'request_conflict')
