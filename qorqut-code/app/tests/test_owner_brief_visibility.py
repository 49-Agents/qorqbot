"""Owner briefs stay private under ordinary Signoff reads, task views and saved replies."""
import asyncio
from dataclasses import replace
import hashlib
from types import SimpleNamespace as NS
import unittest
from unittest.mock import PropertyMock, patch

from qorqut.domains.timeline import Timeline
from qorqut.domains.timeline_delivery import TimelineDelivery
from qorqut.domains.timeline_owner import TimelineOwner
from qorqut.signoffs.ports import PrivateSignoffVisibility
from qorqut.transport import mcp
from qorqut_operations.application.registry import OperationRegistry
from qorqut_operations.contracts import new_id, plain
from qorqut_operations.signoffs.sources import source_key
import test_research_spec_request as research
from test_task_project_lookup import Delegation
from test_timeline_delivery import Caller, Headers

ANSWER = 'Private owner decision for this handoff'
NOTE = 'Private coordinator note for this handoff'


class BriefReaders:
    """The real brief and Task operations, with operation grants intentionally left open."""
    agent = research.ResearchSpecRequestTests.agent
    payload = research.ResearchSpecRequestTests.payload
    ok = research.ResearchSpecRequestTests.ok

    def setUp(self):
        research.ResearchSpecRequestTests.setUp(self)
        self.project_id = self.project if self.scoped else None
        self.source = {'type': 'task', 'id': 'project-work' if self.scoped else 'work', 'project_id': self.project_id}
        self.worker = self.agent('global-worker')
        self.brief = self.ok(self.call(self.coordinator, 'brief_submit',
            **self.payload(scope='project' if self.scoped else 'global')))['signoff']
        self.assertEqual(self.brief['review_project_id'], self.project_id)
        self.target = {'signoff_id': self.brief['id']}

    def call(self, actor, name, key=None, **args):
        if not self.scoped:
            args['scope'] = 'global'
        return self.app.invoke(actor, name, args, {'project_id': self.project_id, 'idempotency_key': key or new_id()})

    def ordinary(self):
        return self.ok(self.call(self.coordinator, 'signoffs_input_create', source=self.source,
                                 request_key='ordinary', form=self.form))['signoff']

    def answer(self, signoff, text=ANSWER):
        result = self.signoffs.respond(replace(self.ctx, project_id=self.project_id), signoff['id'],
            proposal_revision=signoff['proposal_revision'], payload_hash=signoff['payload_hash'],
            expected_status_revision=signoff['status_revision'], idempotency_key=new_id(), notes=text)
        return self.ok(result)['signoff']['decision']['submission_id']

    def configure(self, actor):
        with self.db.transaction() as uow:
            uow.connection.execute("UPDATE installation SET management_coordinator_id=? WHERE id='service'",
                                   (actor.principal_id if actor else None,))

    def rotate(self):
        with self.db.transaction() as uow:
            uow.connection.execute("UPDATE agent_profiles SET name='former',workspace='former',"
                "profile_json=json_set(profile_json,'$.role.id','global-worker') WHERE agent_id=?",
                (self.coordinator.principal_id,))
        successor = self.agent('ordubashy')
        self.configure(successor)
        return successor

    def delegate(self):
        # A live assignment under the original principal, granted even this exact record.
        delegation = Delegation(self.coordinator.principal_id, self.project_id,
            ('signoffs_get', 'signoffs_list', 'signoffs_notes_list', 'signoffs_attention_set', 'signoffs_input_cancel'),
            (self.source['id'],))
        delegation.context_scoped_reads = {'signoffs_list'}
        delegation.selector_kinds = lambda name: {'signoff_id': 'signoffs'}
        scope = delegation.assignment_row['scope_json']
        scope['kind'] = 'project' if self.scoped else 'global'
        scope['record_ids']['signoffs'] = [self.brief['id']]
        self.app.delegation = delegation
        with self.db.transaction() as uow:
            uow.connection.execute("UPDATE agent_profiles SET profile_json=json_insert(profile_json,"
                "'$.scope.global_capabilities[#]', 'manage_delegated_assignments') WHERE agent_id=?",
                (self.coordinator.principal_id,))
        return delegation.context(self.coordinator)

    def assert_private(self, result, *extra):
        for marker in (self.brief['id'], self.brief['title'], self.payload()['title'], self.payload()['owner_ask'],
                       self.payload()['summary'], ANSWER, NOTE, *extra):
            self.assertNotIn(marker, str(result))

    def refused(self, result, *extra):
        self.assert_private(result.to_dict(), *extra)
        self.assertIsNone(result.data)
        self.assertEqual(result.error['code'], 'not_found')

    def reads(self, actor, submission, allowed):
        identity = self.brief['id']
        queries = {
            'detail': self.call(actor, 'signoffs_get', **self.target, submission_id=submission),
            'notes': self.call(actor, 'signoffs_notes_list', **self.target),
            'prefix': self.call(actor, 'signoffs_get', signoff_id=identity[:8]),
            'inferred': self.app.invoke(actor, 'signoffs_get', self.target),
        }
        if actor.delegation_assignment_id:
            # A missing record in a delegation with no explicit scope keeps the usual scope refusal.
            inferred = queries.pop('inferred')
            self.assert_private(inferred.to_dict())
            self.assertEqual(inferred.error['code'], 'scope_required')
        lists = [self.call(actor, 'signoffs_list', responded=True, updated_after=0)]
        if self.scoped and not actor.delegation_assignment_id:
            lists.append(self.app.invoke(actor, 'signoffs_list', {'scope': 'global'}))
        for name, result in queries.items():
            with self.subTest(read=name):
                if allowed:
                    data = self.ok(result)
                    self.assertIn(ANSWER, str(data))
                    if name != 'notes':
                        self.assertIn(self.payload()['owner_ask'], data['signoff']['input']['explanation'])
                    if name == 'detail':
                        self.assertEqual(data['submission']['payload']['notes'], ANSWER)
                else:
                    self.refused(result, submission)
        for result in lists:
            listing = self.ok(result)
            self.assertEqual(listing['counts']['answered'], int(allowed))
            if allowed:
                self.assertEqual(listing['items'][0]['decision']['notes'], ANSWER)
            else:
                self.assert_private(listing, submission)
                self.assertEqual(listing['items'], [])

    def test_only_owner_and_original_direct_current_coordinator_read_answers(self):
        submission = self.answer(self.brief)
        self.reads(self.ctx, submission, True)
        self.reads(self.coordinator, submission, True)
        for name, actor in [('worker', self.worker), ('delegate', self.delegate())]:
            with self.subTest(actor=name):
                self.reads(actor, submission, False)
        self.configure(None)
        with self.subTest(actor='unbound'):
            self.reads(self.coordinator, submission, False)
        successor = self.rotate()
        for name, actor in [('former', self.coordinator), ('successor', successor)]:
            with self.subTest(actor=name):
                self.reads(actor, submission, False)
        self.reads(self.ctx, submission, True)

    def test_cached_and_fresh_changes_recheck_the_reader(self):
        args = {'signoffs_comment': {'text': NOTE}, 'signoffs_source_link': {'source': self.source},
                'signoffs_attention_set': {'attention': {'notify': False}}, 'signoffs_input_cancel': {}}
        saved = {}
        for name, values in args.items():
            key = new_id()
            saved[name] = key, self.ok(self.call(self.coordinator, name, key, **self.target, **values))
        link = saved['signoffs_source_link'][1]['link']
        args['signoffs_source_unlink'] = {'source': self.source, 'link_id': link['id'],
                                          'expected_link_revision': link['revision']}
        key = new_id()
        saved['signoffs_source_unlink'] = key, self.ok(self.call(self.coordinator, 'signoffs_source_unlink', key,
            **self.target, **args['signoffs_source_unlink']))
        for name, (key, response) in saved.items():
            self.assertEqual(self.ok(self.call(self.coordinator, name, key, **self.target, **args[name])), response)
        self.configure(None)
        for name, (key, _) in saved.items():
            for nonce in (key, new_id()):
                with self.subTest(operation=name, saved=nonce == key):
                    self.refused(self.call(self.coordinator, name, nonce, **self.target, **args[name]), link['id'])
        self.assertEqual(self.ok(self.call(self.ctx, 'signoffs_get', **self.target))['signoff']['state'], 'cancelled')

    def test_saved_submission_with_owner_response_is_private_after_revocation(self):
        submission = self.answer(self.brief)
        args = {**self.target, 'submission_id': submission, 'handler_version': 'v1'}
        key = new_id()
        def claim():
            return self.call(self.coordinator, 'signoffs_submission_claim', key, **args)
        saved = self.ok(claim())
        self.assertEqual(saved['submission']['payload']['notes'], ANSWER)
        self.assertEqual(self.ok(claim()), saved)
        self.configure(None)
        self.refused(claim(), submission)

    def test_pending_brief_is_not_mutable_by_a_successor_or_delegate(self):
        delegate = self.delegate()
        for name, args in [('signoffs_attention_set', {'attention': {'notify': False}}), ('signoffs_input_cancel', {})]:
            with self.subTest(agent='delegate', operation=name):
                self.refused(self.call(delegate, name, **self.target, **args))
        successor = self.rotate()
        for actor in (self.coordinator, successor):
            for name, args in [('signoffs_attention_set', {'attention': {'notify': False}}), ('signoffs_input_cancel', {})]:
                with self.subTest(agent=actor.principal_id, operation=name):
                    self.refused(self.call(actor, name, **self.target, **args))
        self.assertEqual(self.ok(self.call(self.ctx, 'signoffs_get', **self.target))['signoff'], self.brief)

    def test_task_still_waits_without_exposing_a_brief_or_its_link(self):
        def task(actor):
            return self.ok(self.call(actor, 'tasks_get', task_id=self.source['id']))['task']
        for actor in (self.coordinator, self.ctx):
            self.assertEqual(task(actor)['input_requests'][0]['id'], self.brief['id'])
        hidden = task(self.worker)
        listing = self.ok(self.call(self.worker, 'tasks_list', statuses=['needs_input']))['tasks']
        for view in (hidden, listing[0]):
            self.assertTrue(view['input_needed'])
            self.assertEqual(view['status'], 'needs_input')
            self.assertEqual(view['input_requests'], [])
            self.assert_private(view)
        with self.db.read() as uow:
            self.assertEqual(self.signoffs.sources.pending(self.worker, [self.source], uow), {source_key(self.source): []})
        ordinary = self.ordinary()
        self.assertEqual([r['id'] for r in task(self.worker)['input_requests']], [ordinary['id']])
        self.answer(ordinary, 'Ordinary answer')
        with self.db.read() as uow:
            key = source_key(self.source)
            self.assertEqual(self.signoffs.sources.decided(self.worker, [self.source], uow)[key]['id'], ordinary['id'])
        self.answer(self.brief)
        self.assertFalse(task(self.worker)['input_needed'])
        with self.db.read() as uow:
            self.assertEqual(self.signoffs.sources.decided(self.worker, [self.source], uow), {})
            self.assertEqual(self.signoffs.sources.decided(self.ctx, [self.source], uow)[key]['id'], self.brief['id'])

    def test_host_and_grants_can_still_narrow_a_direct_read(self):
        ordinary = self.ordinary()
        key = new_id()
        def comment():
            return self.call(self.coordinator, 'signoffs_comment', key, signoff_id=ordinary['id'], text='Ordinary note')
        saved = self.ok(comment())
        self.signoffs.ports = replace(self.signoffs.ports, narrowing=PrivateSignoffVisibility({'brief_submit': lambda *_: False}))
        self.refused(self.call(self.coordinator, 'signoffs_get', **self.target))
        listing = self.ok(self.call(self.worker, 'signoffs_list'))
        self.assertEqual([r['id'] for r in listing['items']], [ordinary['id']])
        self.assertEqual(self.ok(self.call(self.ctx, 'signoffs_get', **self.target))['signoff'], self.brief)
        self.policy.modes['signoffs_get'] = 'deny'
        self.assertEqual(self.call(self.ctx, 'signoffs_get', **self.target).error['code'], 'policy_denied')
        self.assertEqual(self.ok(comment()), saved)
        requests = self.ok(self.call(self.worker, 'tasks_get', task_id=self.source['id']))['task']['input_requests']
        self.assertEqual([r.get('unavailable') for r in requests], [True])

    def test_global_and_project_reach_and_wrong_scope_suggestions(self):
        if self.scoped:
            outside = replace(self.coordinator, allowed_project_ids=frozenset())
            self.assertEqual(self.ok(self.app.invoke(outside, 'signoffs_list', {'scope': 'global'}))['items'], [])
            self.refused(self.app.invoke(outside, 'signoffs_get', self.target))
        else:
            result = self.app.invoke(self.worker, 'signoffs_get', self.target, {'project_id': self.project})
            self.refused(result)
            self.assertNotIn('details', result.error)
            outside = replace(self.coordinator, global_capabilities=frozenset())
            self.assertEqual(self.call(outside, 'signoffs_list').error['code'], 'forbidden')
        self.refused(self.call(self.worker, 'signoffs_get', signoff_id=self.brief['id'][:13]))

    def test_owner_reads_legacy_brief_without_structured_evidence_after_rotation(self):
        with self.db.transaction() as uow:
            repo = uow.repository('signoffs', project_id=self.project_id)
            row = repo.get(self.brief['id'])
            raw = b'{}'
            legacy = repo.insert({**row, 'id': new_id(), 'request_key': None, 'change_set': raw,
                'legacy_evidence_json': {'legacy': True}, 'payload_hash': hashlib.sha256(raw).hexdigest(),
                'updated_sequence': uow.next_sequence('signoffs')})
        successor = self.rotate()
        self.refused(self.call(successor, 'signoffs_get', signoff_id=legacy['id']), legacy['id'])
        view = self.ok(self.call(self.ctx, 'signoffs_get', signoff_id=legacy['id']))['signoff']
        self.assertEqual(view['input'], self.brief['input'])
        with self.db.read() as uow:
            self.assertEqual(uow.repository('signoffs', project_id=self.project_id).get(legacy['id']), legacy)

    def timeline(self):
        registry = OperationRegistry(self.registry.entries())
        for descriptor in self.registry.installed():
            registry.register(descriptor)
        self.app.registry = registry
        runtime = NS(application=self.app, registry=registry, database=self.db)
        Timeline(runtime).register()
        TimelineOwner(runtime).register()
        runtime.timeline_delivery = TimelineDelivery(runtime)
        registry.freeze()
        return runtime

    def test_timeline_hides_links_counts_and_copied_sources_but_keeps_filing(self):
        self.timeline()
        view = self.ok(self.app.invoke(self.ctx, 'timeline_view', {'item': self.source}))
        self.assertEqual(view['state']['questions'][0]['signoff_id'], self.brief['id'])
        self.assertEqual(view['further']['approvals'], 1)
        self.answer(self.brief)
        ordinary = self.ordinary()
        item = {'type': 'project', 'id': self.project, 'project_id': self.project} if self.scoped else self.source
        text = 'Keep the existing schedule.'
        self.ok(self.app.invoke(self.coordinator, 'timeline_file', {'item': item, 'changes': [
            {'action': 'add', 'kind': 'fact', 'text': 'Ordinary filing'}],
            'sources': [{'ref': 'thread:1', 'quote': 'Ordinary quote'}]}, {'idempotency_key': new_id()}))
        self.ok(self.app.invoke(self.coordinator, 'timeline_file_answer',
            {**self.target, 'kind': 'decision', 'text': text, 'item': item}, {'idempotency_key': new_id()}))

        def history(actor, item, **more):
            name = 'timeline_view' if actor == self.ctx else 'timeline_get'
            return self.ok(self.app.invoke(actor, name, {'item': item, 'history': True, 'scope': 'global', **more}))

        for actor in (self.coordinator, self.ctx):
            self.assertEqual(history(actor, item)['entries'][-1]['sources'],
                             [{'quote': ANSWER, 'ref': 'signoff:' + self.brief['id']}])
            self.assertIn(self.brief['id'], [x['id'] for x in history(actor, self.source)['links']['approvals']])
        successor = self.rotate()
        for actor in (self.worker, self.coordinator, successor):
            with self.subTest(actor=actor.principal_id):
                page = history(actor, item, limit=1)
                self.assertEqual(page['entries'][0]['sources'], [{'ref': 'thread:1', 'quote': 'Ordinary quote'}])
                entry = history(actor, item, cursor=page['next_cursor'])['entries'][0]
                self.assertEqual((entry['text'], entry['sources']), (text, []))
                task_history = history(actor, self.source)
                self.assert_private(task_history)
                self.assertEqual([x['id'] for x in task_history['links']['approvals']], [ordinary['id']])
        self.assertIn(ANSWER, str(history(self.ctx, item)))

    def test_task_timeline_and_mcp_delivery_count_only_permitted_briefs(self):
        runtime = self.timeline()
        self.ok(self.app.invoke(self.coordinator, 'timeline_file', {'item': self.source, 'changes': [
            {'action': 'add', 'kind': 'goal', 'text': 'Complete the task.'}]}, {'idempotency_key': new_id()}))
        task = self.ok(self.call(self.coordinator, 'tasks_get', task_id=self.source['id']))['task']
        # A principal ID alone does not prove direct access.
        self.assertNotIn('approval', runtime.timeline_delivery.chain(self.coordinator.principal_id, None, task))
        for actor in (self.coordinator, self.worker):
            info = self.ok(self.app.invoke(actor, 'timeline_get', {'item': self.source, 'scope': 'global'}))
            transport = mcp.MCPTransport(runtime, None, None, caller=Caller(actor))
            request = NS(request=NS(headers=Headers(), scope={}), meta={})
            with patch.object(type(transport.server), 'request_context', new_callable=PropertyMock, return_value=request):
                result = asyncio.run(transport._single_result_timed('tasks_get', {'task_id': self.source['id']},
                                     NS(principal=actor.principal), 'request', {}))
            delivered = plain(result)['data']['timeline']
            self.assertIn('Complete the task.', delivered)
            for view in (info['text'], delivered):
                self.assertEqual('1 approval' in view, actor == self.coordinator)


class GlobalBriefReaders(BriefReaders, unittest.TestCase):
    scoped = False


class ProjectBriefReaders(BriefReaders, unittest.TestCase):
    scoped = True


class OwnerBriefSubmittedVisibilityTests(unittest.TestCase):
    agent = research.ResearchSpecRequestTests.agent
    payload = research.ResearchSpecRequestTests.payload
    submit = research.ResearchSpecRequestTests.submit
    ok = research.ResearchSpecRequestTests.ok

    def setUp(self):
        research.ResearchSpecRequestTests.setUp(self)
        self.card = self.ok(self.submit())["signoff"]

    def test_owner_and_coordinator_only(self):
        for caller in (self.ctx, self.coordinator, self.agent("global-worker")):
            with self.subTest(caller=caller.principal_id):
                allowed = caller in (self.ctx, self.coordinator)
                detail = self.app.invoke(caller, "signoffs_get", {"scope": "global", "signoff_id": self.card["id"]})
                if allowed:
                    self.assertEqual(self.ok(detail)["signoff"]["id"], self.card["id"])
                else:
                    self.assertEqual(detail.error["code"], "not_found")
                listing = self.ok(self.app.invoke(caller, "signoffs_list", {"scope": "global"}))
                self.assertEqual(self.card["id"] in {row["id"] for row in listing["items"]}, allowed)

    def test_delegated_coordinator_is_not_a_brief_reader(self):
        delegated = replace(self.coordinator, delegation_assignment_id=new_id(),
                            delegation_binding_id=new_id(), delegation_generation=1)
        with self.db.read() as uow:
            self.assertFalse(self.signoffs._brief_readable(delegated, uow))
