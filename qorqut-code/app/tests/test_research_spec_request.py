"""The research/spec handoff is an owner-only request for evidence, never approval of work."""
from dataclasses import replace
import unittest

from qorqut_operations.contracts import new_id, plain
import test_signoff_sources as fixture
import test_signoff_acknowledge as agents


class ResearchSpecRequestTests(unittest.TestCase):
    task = fixture.SignoffSourceTests.task
    invoke = fixture.SignoffSourceTests.invoke
    agent = agents.AcknowledgeTests.agent

    def setUp(self):
        fixture.SignoffSourceTests.setUp(self)
        self.coordinator = agents.AcknowledgeTests.coordinator(self)
        with self.db.transaction() as uow:
            uow.connection.execute("UPDATE installation SET management_coordinator_id=? WHERE id='service'",
                                   (self.coordinator.principal_id,))

    def payload(self, **changes):
        return {'scope': 'global', 'source': self.source, 'request_key': 'spec-turn-17', 'kind': 'spec',
                'title': 'Requirements from the client calls',
                'owner_ask': 'Find the original quotes and compare the two sheds separately.',
                'summary': 'Two sheds were offered; the second quote has not been read.',
                'prompt': 'Distinguish client requirements from open questions.\nDo not invent decisions.',
                'sources': [{'label': 'First quote', 'reference': 'project:research/notes/quote.md',
                             'purpose': 'Find the sizes and prices', 'location': 'lines 7-15',
                             'status': 'inspected'}],
                'missing_sources': ['The second call recording has not been provided.'], **changes}

    def submit(self, payload=None, ctx=None, *, transport_key=None):
        # Each submission is a separate MCP request: durable identity must not depend on a transport nonce.
        return self.app.invoke(ctx or self.coordinator, 'brief_submit',
                               payload if payload is not None else self.payload(), {'idempotency_key': transport_key or new_id()})

    def ok(self, result):
        self.assertEqual(result.status, 'ok', result.error)
        return plain(result.data)

    def count(self, table):
        with self.db.read() as uow:
            return uow.connection.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0]

    def test_request_is_portable_owner_only_and_cannot_execute(self):
        initial = self.task()
        args = self.payload()
        s = self.ok(self.submit(args))['signoff']
        self.assertEqual(s['category'], 'input_request')
        self.assertEqual(s['input']['response_policy'], 'owner_only')
        explanation = s['input']['explanation']
        for text in (args['prompt'], args['sources'][0]['label'], args['sources'][0]['reference'],
                     args['owner_ask'], args['summary'], args['sources'][0]['purpose'],
                     args['sources'][0]['location'], args['missing_sources'][0]):
            self.assertIn(text, explanation)
        self.assertEqual(self.task()['status'], 'needs_input')
        self.assertEqual([r['id'] for r in self.task()['input_requests']], [s['id']])
        self.assertEqual(self.count('jobs'), 0)
        reply = 'Use the interview transcript.\nAlso add the pricing question as a follow-up.'
        response = self.signoffs.respond(self.ctx, s['id'], proposal_revision=s['proposal_revision'],
            payload_hash=s['payload_hash'], expected_status_revision=s['status_revision'],
            idempotency_key=new_id(), notes=reply)
        answered = self.ok(response)['signoff']
        self.assertEqual(answered['state'], 'answered')
        with self.db.read() as uow:
            note = uow.connection.execute('SELECT body FROM signoff_notes WHERE signoff_id=?', (s['id'],)).fetchone()
            self.assertIn(reply, note['body'])
        self.assertEqual(self.task()['work_status'], initial['work_status'])
        self.assertEqual(self.count('jobs'), 0)

    def test_replay_is_idempotent_before_and_after_an_owner_reply(self):
        s = self.ok(self.submit())['signoff']
        self.assertEqual(self.ok(self.submit())['signoff']['id'], s['id'])
        response = self.signoffs.respond(self.ctx, s['id'], proposal_revision=s['proposal_revision'],
            payload_hash=s['payload_hash'], expected_status_revision=s['status_revision'],
            idempotency_key=new_id(), notes='Revisit next month; do not act.')
        self.ok(response)
        retried = self.ok(self.submit())['signoff']
        self.assertEqual((retried['id'], retried['state']), (s['id'], 'answered'))
        self.assertEqual(self.count('signoffs'), 1)
        self.assertEqual(self.count('signoff_source_links'), 1)
        self.assertFalse(self.task()['input_needed'])
        changed = self.submit(self.payload(prompt='A different objective with the old key'))
        self.assertEqual(changed.status, 'error')
        self.assertEqual(self.count('signoffs'), 1)

    def test_worker_owner_and_delegated_coordinator_are_not_issuers(self):
        delegated = replace(self.coordinator, delegation_assignment_id=new_id(), delegation_binding_id=new_id(),
                            delegation_generation=1)
        for ctx in (self.agent('global-worker'), self.ctx, delegated):
            with self.subTest(kind=ctx.principal_kind, delegated=bool(ctx.delegation_assignment_id)):
                self.assertEqual(self.submit(ctx=ctx).status, 'error')
                self.assertEqual(self.count('signoffs'), 0)
        # Role alone is insufficient when the installation has no active coordinator binding.
        with self.db.transaction() as uow:
            uow.connection.execute("UPDATE installation SET management_coordinator_id=NULL WHERE id='service'")
        self.assertEqual(self.submit().status, 'error')
        self.assertEqual(self.count('signoffs'), 0)

    def test_real_task_source_and_its_write_authority_are_required(self):
        for source in (None, {'type': 'task', 'id': 'no-such-task', 'project_id': None},
                       {'type': 'reference', 'id': 'not-a-task', 'project_id': None},
                       {'type': 'task', 'id': 'work', 'project_id': self.project}):
            with self.subTest(source=source):
                body = self.payload()
                if source is None:
                    del body['source']
                else:
                    body['source'] = source
                self.assertEqual(self.submit(body).status, 'error')
        self.policy.modes['tasks_comment'] = 'deny'
        self.assertEqual(self.submit().status, 'error')
        self.assertEqual(self.count('signoffs'), 0)
        self.assertEqual(self.count('signoff_source_links'), 0)

    def test_no_evidence_without_an_explicit_gap(self):
        self.assertEqual(self.submit(self.payload(sources=[], missing_sources=[])).status, 'error')
        self.assertEqual(self.count('signoffs'), 0)
        args = self.payload(kind='research', sources=[])
        s = self.ok(self.submit(args))['signoff']
        self.assertIn(args['missing_sources'][0], s['input']['explanation'])

    def test_general_brief_displays_located_only_sources_without_claiming_inspection(self):
        args = self.payload(kind='general')
        source = args['sources'][0]
        source['status'] = 'located_only'
        s = self.ok(self.submit(args))['signoff']
        self.assertIn(source['label'], s['input']['explanation'])
        self.assertIn(source['reference'], s['input']['explanation'])
        self.assertRegex(s['input']['explanation'].lower(), r'located.only|not inspected|not read')
        self.assertFalse(s['input']['choices'])

    def test_excess_evidence_is_rejected_instead_of_truncated(self):
        args = self.payload(summary='A' * 2750, prompt='B' * 5700)
        self.assertEqual(self.submit(args).status, 'error')
        self.assertEqual(self.count('signoffs'), 0)

    def test_transport_replay_cannot_bypass_revoked_coordinator_identity(self):
        nonce = new_id()
        self.ok(self.submit(transport_key=nonce))
        with self.db.transaction() as uow:
            uow.connection.execute("UPDATE installation SET management_coordinator_id=NULL WHERE id='service'")
        result = self.submit(transport_key=nonce)
        self.assertEqual(result.status, 'error')
        self.assertEqual(self.count('signoffs'), 1)

    def test_verbatim_excerpt_retains_whitespace_and_attachment_guidance(self):
        excerpt = '  Client: Keep the source as-is.\n\n```\n\tOwner: Please send the details.  '
        args = self.payload()
        original = args['sources'][0]
        args['sources'] = [{**original, 'excerpt': excerpt, 'access': 'excerpt_in_brief'},
                           {**original, 'label': 'Full discussion archive', 'reference': 'project:archive/raw.txt'},
                           {**original, 'label': 'Shared export', 'reference': 'https://example.test/meeting.txt',
                            'access': 'recipient_can_open'}]
        s = self.ok(self.submit(args))['signoff']
        explanation = s['input']['explanation']
        self.assertIn('\n````\n' + excerpt + '\n````\n', explanation)
        self.assertIn('Owner must include the original before handing off.', explanation)
        self.assertIn('Recipient can open this reference.', explanation)

    def test_uninspected_sources_cannot_claim_verbatim_evidence(self):
        args = self.payload()
        for updates in ({'status': 'located_only', 'excerpt': 'A claim never verified.'},
                        {'access': 'excerpt_in_brief'}):
            with self.subTest(updates=updates):
                args['sources'] = [{**self.payload()['sources'][0], **updates}]
                result = self.submit(args)
                self.assertEqual(result.status, 'error')
                self.assertEqual(result.error['code'], 'validation_error')
        self.assertEqual(self.count('signoffs'), 0)
