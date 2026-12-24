"""The research/spec handoff is an owner-only request for evidence, never approval of work."""
from dataclasses import replace
import json
import unittest

from qorqut.signoffs.ports import PrivateSignoffVisibility
from qorqut_operations.contracts import new_id, plain
from qorqut_operations.global_agents import is_coordinator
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
                'title': 'Garden shed quotes',
                'owner_ask': 'Find the original quotes and compare the two sheds separately.',
                'summary': 'Two sheds were offered; the second quote has not been read.',
                'prompt': 'Start with the first quote, then check the Task.',
                'sources': [{'layer': 'context', 'label': 'First quote', 'reference': 'project:research/notes/quote.md',
                             'purpose': 'Find the sizes and prices', 'location': 'lines 7-15',
                             'status': 'inspected'}],
                'missing_sources': ['Operations: Task thread not accessible.', 'Context: Second quote unavailable.'], **changes}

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
        sections = ["## Owner's request", '## Background and developments', '## Where to start',
                    '## Context', '## Gaps and access limits']
        offsets = [explanation.index(section) for section in sections]
        self.assertEqual(offsets, sorted(offsets))
        self.assertNotIn('No original inspected', explanation)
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
        changed = self.submit(self.payload(prompt=self.payload()['prompt'] + ' A different objective with the old key'))
        self.assertEqual(changed.status, 'error')
        self.assertEqual(self.count('signoffs'), 1)

    def test_old_card_replays_without_reissuing_or_bypassing_new_validation(self):
        from unittest.mock import patch
        from qorqut_operations.signoffs import owner_brief
        render = owner_brief.form_for
        args = self.payload(prompt="Separate the products.")
        del args["sources"][0]["layer"]
        with patch.object(owner_brief, "form_for", lambda payload, **kw: render(payload, legacy=True)):
            original = self.ok(self.submit(args))['signoff']
        replayed = self.ok(self.submit(args))['signoff']
        self.assertEqual(replayed['id'], original['id'])
        self.assertEqual(replayed['input']['explanation'], original['input']['explanation'])
        self.assertEqual(self.submit({**args, 'request_key': 'new'}).status, 'error')
        self.assertEqual(self.count('signoffs'), 1)

    def test_title_is_two_or_three_words_with_no_kind_in_front(self):
        self.assertEqual(self.ok(self.submit())['signoff']['input']['title'], 'Garden shed quotes')
        for key, title in (('one', 'Requirements'), ('five', 'Requirements from the client calls')):
            self.assertEqual(self.submit(self.payload(request_key=key, title=title)).error['code'], 'validation_error')
        self.assertEqual(self.count('signoffs'), 1)

    def test_retry_of_a_brief_named_with_its_kind_replays(self):
        # Briefs filed before short names carry their kind in front and can be longer; a retry returns the same card.
        from unittest.mock import patch
        from qorqut_operations.signoffs import owner_brief
        render = owner_brief.form_for
        args, old = self.payload(title='Requirements from the client calls'), 'Spec brief: Requirements from the client calls'
        with patch.object(owner_brief, 'form_for', lambda payload, **kw: render(payload, previous_title=old)):
            original = self.ok(self.submit(args))['signoff']
        self.assertEqual(original['input']['title'], old)
        replay = self.ok(self.submit(args))['signoff']
        self.assertEqual((replay['id'], replay['input']['title']), (original['id'], old))
        self.assertEqual(self.count('signoffs'), 1)

    def test_task_pointers_are_executable_in_their_original_scope(self):
        for source in (self.source, {"type": "task", "id": "project-work", "project_id": self.project}):
            scope = "project" if source["project_id"] else "global"
            card = self.ok(self.submit(self.payload(scope=scope, source=source)))["signoff"]
            guide = card["input"]["explanation"]
            lookup = json.loads(guide.split("Source Task · `tasks_get` `", 1)[1].split("`", 1)[0])
            self.assertEqual(lookup.pop("response_detail"), "full")
            self.assertEqual(lookup.pop("project_id", None), source["project_id"])
            self.assertEqual(lookup.get("scope"), None if self.project == source["project_id"] else "global")
            task = self.invoke("tasks_get", lookup, project=source["project_id"])["task"]
            self.assertEqual(task["id"], source["id"])

    def test_retry_of_layered_guide_without_task_pointer_keeps_exact_body(self):
        from unittest.mock import patch
        from qorqut_operations.signoffs import owner_brief
        args = self.payload()
        render = owner_brief.form_for
        old = render(args)["explanation"].replace(owner_brief._task_pointer(self.source) + "\n\n", "")
        with patch.object(owner_brief, "form_for", lambda payload, **kw: render(payload, previous_text=old)):
            original = self.ok(self.submit(args))["signoff"]
        replay = self.ok(self.submit(args))["signoff"]
        self.assertEqual((replay["id"], replay["input"]["explanation"]), (original["id"], old))
        self.assertEqual(self.submit({**args, "summary": "Changed text"}).error["code"], "request_conflict")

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

    def test_each_layer_needs_pointers_or_a_specific_gap(self):
        for gaps in ([], ["Operations: "], ["Context: other call missing."]):
            with self.subTest(gaps=gaps):
                result = self.submit(self.payload(missing_sources=gaps))
                self.assertEqual(result.error['code'], 'validation_error')
        self.assertEqual(self.count('signoffs'), 0)

    def test_large_reading_list_groups_sources_and_keeps_reading_order(self):
        source = self.payload()['sources'][0]
        sources = [dict(source, label=f"Interview {i}") for i in range(15)]
        sources.append(dict(source, layer="operations", label="Review thread", reference="Task 7"))
        for kind in ("general", "research", "spec"):
            args = self.payload(kind=kind, request_key=kind, sources=sources, missing_sources=[])
            guide = self.ok(self.submit(args))["signoff"]["input"]["explanation"]
            labels = ["## Operations", "Review thread", "## Context", "Interview 0", "Interview 14"]
            offsets = [guide.index(label) for label in labels]
            self.assertEqual(offsets, sorted(offsets))
            self.assertNotIn("Done when:", guide)

    def test_general_brief_displays_located_only_sources_without_claiming_inspection(self):
        args = self.payload(kind='general')
        source = args['sources'][0]
        source['status'] = 'located_only'
        s = self.ok(self.submit(args))['signoff']
        self.assertIn(source['label'], s['input']['explanation'])
        self.assertIn(source['reference'], s['input']['explanation'])
        self.assertRegex(s['input']['explanation'].lower(), r'located.only|not inspected|not read')
        self.assertIn('No original inspected', s['input']['explanation'])
        self.assertFalse(s['input']['choices'])

    def test_rendered_limit_includes_headings_and_access_notes(self):
        from qorqut_operations.signoffs.owner_brief import form_for
        args = self.payload()
        original = args['sources'][0]
        args['sources'] = [dict(original, label=f'Interview {i}', access='excerpt_in_brief',
                                excerpt='A' * 4200) for i in range(4)]
        args['summary'] += 'é' * (20_000 - len(form_for(args)['explanation']))
        text = form_for(args)['explanation']
        self.assertEqual(len(text), 20_000)
        rejected = self.submit({**args, 'summary': args['summary'] + 'x'})
        self.assertEqual(rejected.error['code'], 'validation_error')
        self.assertIn('20001', rejected.error['message'])
        self.assertEqual(self.count('signoffs'), 0)
        card = self.ok(self.submit(args))['signoff']
        result = self.ok(self.app.invoke(self.ctx, 'signoffs_get', {'scope': 'global', 'signoff_id': card['id']}))
        self.assertEqual(result['signoff']['input']['explanation'], text)

    def test_transport_replay_cannot_bypass_revoked_coordinator_identity(self):
        nonce = new_id()
        self.ok(self.submit(transport_key=nonce))
        with self.db.transaction() as uow:
            uow.connection.execute("UPDATE installation SET management_coordinator_id=NULL WHERE id='service'")
        result = self.submit(transport_key=nonce)
        self.assertEqual(result.status, 'error')
        self.assertEqual(self.count('signoffs'), 1)

    def check_update_replay(self, operation, project):
        # Narrow visibility in this fixture while keeping the caller active and the operation granted.
        visibility = PrivateSignoffVisibility({
            'brief_submit': lambda ctx, uow: is_coordinator(uow.connection, ctx.principal_id),
        })
        self.signoffs.ports = replace(self.signoffs.ports, narrowing=visibility)
        payload = self.payload()
        if project:
            del payload['scope']
            payload['source'] = {'type': 'task', 'id': 'project-work', 'project_id': project}
        brief = self.ok(self.submit(payload))['signoff']
        self.assertEqual(brief['review_project_id'], project)
        # A full id and explicit scope reach receipt lookup without first inferring scope from a visible row.
        target = {'signoff_id': brief['id']}
        if not project:
            target['scope'] = 'global'
        args = {**target, 'attention': {'notify': False}} if operation == 'signoffs_attention_set' else target

        def update(key):
            return self.app.invoke(self.coordinator, operation, args, {'project_id': project, 'idempotency_key': key})

        nonce = new_id()
        saved = self.ok(update(nonce))
        self.assertIn(payload['owner_ask'], saved['signoff']['input']['explanation'])
        if operation == 'signoffs_attention_set':
            self.assertFalse(saved['signoff']['attention']['notify'])
            # The exact retry must return the saved response without undoing the owner's later edit.
            current = self.invoke(operation, {**target, 'attention': {'notify': True, 'reason': 'Private reminder'}},
                                  project=project)
            self.assertTrue(current['signoff']['attention']['notify'])
        else:
            self.assertEqual(saved['signoff']['state'], 'cancelled')
            current = saved
        receipts = self.count('idempotency_receipts')
        self.assertEqual(self.ok(update(nonce)), saved)

        with self.db.transaction() as uow:
            uow.connection.execute("UPDATE installation SET management_coordinator_id=NULL WHERE id='service'")
        for key in (nonce, new_id()):
            with self.subTest(cached=key == nonce):
                result = update(key)
                self.assertEqual(result.status, 'error')
                self.assertEqual(result.error['code'], 'not_found')
                self.assertIsNone(result.data)
                response = str(result.to_dict())
                for private in (brief['id'], payload['title'], payload['owner_ask'], payload['summary'],
                                'Private reminder'):
                    self.assertNotIn(private, response)

        self.assertEqual(self.invoke('signoffs_get', target, project=project), current)
        self.assertEqual(self.count('idempotency_receipts'), receipts)
        self.assertEqual(self.count('signoffs'), 1)
        self.assertEqual(self.count('signoff_source_links'), 1)

    def test_global_attention_replay_rechecks_visibility(self):
        self.check_update_replay('signoffs_attention_set', None)

    def test_project_attention_replay_rechecks_visibility(self):
        self.check_update_replay('signoffs_attention_set', self.project)

    def test_global_cancellation_replay_rechecks_visibility(self):
        self.check_update_replay('signoffs_input_cancel', None)

    def test_project_cancellation_replay_rechecks_visibility(self):
        self.check_update_replay('signoffs_input_cancel', self.project)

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

    def test_reader_access_unverified_is_explicit_and_omitted_access_keeps_its_default(self):
        args = self.payload(kind='general')
        source = args['sources'][0]
        default = self.ok(self.submit(args))['signoff']['input']['explanation']
        self.assertIn('Inspected. Owner must include the original before handing off.', default)
        self.assertNotIn('Reader access unconfirmed.', default)

        args = self.payload(kind='general', request_key='reader-access-unverified')
        args['sources'][0]['access'] = 'unverified'
        explanation = self.ok(self.submit(args))['signoff']['input']['explanation']
        self.assertIn('Inspected. Reader access unconfirmed. Try the cited source.', explanation)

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
