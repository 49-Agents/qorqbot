"""Canonical owner intake through the actual Signoff, inbox and handling operations."""
from contextlib import closing
from dataclasses import replace
import json
import sqlite3
import unittest

from qorqut.composition import public_ids as host_public_ids
from qorqut_operations.contracts import DomainError, new_id, plain
from qorqut_operations.records import public_ids, public_inputs
from qorqut_operations.storage.database import Database
import test_inbox_signoff_notes as inbox_fixture
import test_signoff_sources as source_fixture

# A snooze that has not passed: a reply is not a due time.
FUTURE = '2099-01-01T00:00:00.000000Z'
STAMP = '2026-12-15T00:00:00.000000Z'


class SubmissionTests(unittest.TestCase):
    setUp = inbox_fixture.SignoffInboxNotesTests.setUp
    agent = inbox_fixture.SignoffInboxNotesTests.agent
    coordinator = inbox_fixture.SignoffInboxNotesTests.coordinator
    post = inbox_fixture.SignoffInboxNotesTests.post
    posted = inbox_fixture.SignoffInboxNotesTests.posted
    respond = inbox_fixture.SignoffInboxNotesTests.respond
    inbox_result = inbox_fixture.SignoffInboxNotesTests.inbox_result
    item = inbox_fixture.SignoffInboxNotesTests.item
    stored = inbox_fixture.SignoffInboxNotesTests.stored
    invoke = source_fixture.SignoffSourceTests.invoke

    def event_id(self, item):
        """The stored integer ID behind the public one an inbox row shows."""
        with self.db.read() as uow:
            return public_inputs.inbox_event_id(uow.connection, item['id'])

    def submit(self, signoff, key=None, **args):
        return self.signoffs.respond(self.ctx, signoff['id'], proposal_revision=signoff['proposal_revision'],
            payload_hash=signoff['payload_hash'], expected_status_revision=signoff['status_revision'],
            idempotency_key=key or new_id(), **args)

    def read_submission(self, signoff, submission_id=None, ctx=None):
        if submission_id is None:
            current = self.app.invoke(ctx or self.worker,'signoffs_get',{'scope':'global','signoff_id':signoff['id']})
            self.assertEqual(current.status,'ok',current.error)
            submission_id = plain(current.data)['signoff']['decision']['submission_id']
        result = self.app.invoke(ctx or self.worker, 'signoffs_get', {'scope':'global', 'signoff_id':signoff['id'],
            'submission_id':submission_id})
        self.assertEqual(result.status,'ok',result.error)
        return plain(result.data)['submission']

    def handle_op(self, name, signoff, submission, *, ctx=None, key=None, **args):
        return self.app.invoke(ctx or self.worker, 'signoffs_submission_'+name,
            {'scope':'global','signoff_id':signoff['id'],'submission_id':submission['id'],**args},
            {'idempotency_key':key or new_id()})

    def ok(self, result):
        self.assertEqual(result.status,'ok',result.error)
        return plain(result.data)

    def test_whole_submission_original_receipt_and_single_event(self):
        signoff = self.posted(self.worker)
        text = 'Read all of this. ' * 400
        key = new_id()
        first = self.ok(self.submit(signoff,key,notes=text))
        identity = first['signoff']['decision']['submission_id']
        full = self.read_submission(signoff,identity)
        self.assertEqual(full['payload']['notes'],text)
        self.assertEqual((full['principal_id'],full['principal_kind'],full['principal_role']), (self.owner,'human','owner'))
        self.assertEqual(full['proposal']['preview_json']['input'],signoff['input'])
        self.assertEqual(self.item(signoff['id'])['submission_id'],identity)
        replay = self.ok(self.submit(signoff,key,notes=text))
        self.assertTrue(replay['replayed'])
        self.assertEqual(replay['signoff'],first['signoff'])
        conflict = self.submit(signoff,key,notes='Changed input')
        self.assertEqual(conflict.error['code'],'idempotency_conflict')
        with self.db.read() as uow:
            self.assertEqual(uow.connection.execute('SELECT count(*) FROM signoff_submissions').fetchone()[0],1)
            self.assertEqual(uow.connection.execute("SELECT count(*) FROM inbox_events WHERE source_id=? AND event_type='response_submitted'",(signoff['id'],)).fetchone()[0],1)
        with self.assertRaises(DomainError), self.db.transaction() as uow:
            uow.connection.execute("UPDATE signoff_submissions SET payload_json='{}' WHERE id=?",(identity,))

    def test_questionnaire_preserves_every_answer_not_just_preview(self):
        form = {'schema_version':2,'kind':'question','title':'Two asks','explanation':'Please answer.',
            'questions':[{'id':'a','prompt':'First?','selection_mode':'none'},
                         {'id':'b','prompt':'Second?','selection_mode':'none'}]}
        signoff = self.ok(self.app.invoke(self.worker,'signoffs_input_create',{'scope':'global','request_key':'grouped','form':form}, {'idempotency_key':new_id()}))['signoff']
        answers = [{'question_id':'a','selected_choices':[],'notes':'First request ' * 200},
                   {'question_id':'b','selected_choices':[],'notes':'Second request ' * 200}]
        self.ok(self.submit(signoff,answers=answers,notes='And do not publish.'))
        full = self.read_submission(signoff)
        self.assertEqual(full['payload']['answers'],answers)
        self.assertEqual(full['payload']['notes'],'And do not publish.')
        with self.db.read() as uow:
            self.assertEqual(uow.connection.execute('SELECT count(*) FROM signoff_submissions').fetchone()[0],1)

    def test_stale_submit_does_not_create_an_envelope(self):
        signoff = self.posted(self.worker)
        stale = {**signoff,'status_revision':signoff['status_revision']+1}
        result = self.submit(stale,notes='Never accepted')
        self.assertEqual(result.error['code'],'stale_signoff')
        with self.db.read() as uow:
            self.assertEqual(uow.connection.execute('SELECT count(*) FROM signoff_submissions').fetchone()[0],0)

    def test_no_recipient_recovers_after_restart_without_duplicate_delivery(self):
        signoff = self.posted(self.worker)
        with self.db.transaction() as uow:
            profile = uow.repository('agent_profiles',project_id=None).get(self.worker.principal_id)
            disabled = {**profile['profile_json'],'status':'disabled'}
            uow.repository('agent_profiles',project_id=None).update(self.worker.principal_id,{'profile_json':disabled},expected_revision=profile['revision'])
        self.ok(self.submit(signoff,notes='Keep me durable'))
        with self.db.read() as uow:
            self.assertIsNone(uow.connection.execute('SELECT event_id FROM signoff_submission_state').fetchone()[0])
            self.assertEqual(uow.connection.execute('SELECT count(*) FROM inbox_changes').fetchone()[0],0)
        self.db.close()
        self.db = Database(self.root/'state.sqlite',assembly=self.db.assembly).open_existing()
        self.addCleanup(self.db.close)
        self.app.database = self.signoffs.database = self.db
        with self.db.transaction() as uow:
            uow.repository('agent_profiles',project_id=None).update(self.worker.principal_id,{'profile_json':profile['profile_json']},expected_revision=profile['revision']+1)
        self.worker = replace(self.worker,profile_revision=profile['revision']+2)
        self.assertEqual(self.item(signoff['id'])['submission_status'],'pending')
        with self.db.transaction():
            pass
        with self.db.read() as uow:
            self.assertEqual(uow.connection.execute("SELECT count(*) FROM inbox_events WHERE source_id=? AND event_type='response_submitted'",(signoff['id'],)).fetchone()[0],1)

    def test_unrelated_write_routes_backlog_without_reading_canonical_payloads(self):
        # Published but not handled: the exact events must survive other database writes.
        expected = {}
        for index in range(8):
            signoff = self.posted(self.worker, key='backlog-' + str(index))
            self.ok(self.submit(signoff, notes='Owner follow-up ' + str(index)))
            expected[signoff['id']] = self.event_id(self.item(signoff['id']))

        def no_payload(action, table, column, _database, _trigger):
            if action == sqlite3.SQLITE_READ and (table, column) == ('signoff_submissions', 'payload_json'):
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        connection = None
        try:
            with self.db.transaction() as uow:
                connection = uow.connection
                connection.set_authorizer(no_payload)
                # An unrelated persistent update; automatic finalization still rechecks the backlog.
                uow.connection.execute("UPDATE installation SET management_coordinator_id=management_coordinator_id WHERE id='service'")
        finally:
            if connection is not None:
                connection.set_authorizer(None)
        with self.db.read() as uow:
            rows = uow.connection.execute("SELECT s.signoff_id,e.id FROM signoff_submissions s "
                "JOIN signoff_submission_state p ON p.submission_id=s.id "
                "JOIN inbox_events e ON e.id=p.event_id WHERE p.status='pending'").fetchall()
            self.assertEqual(dict((row[0],row[1]) for row in rows), expected)
            duplicates = uow.connection.execute("SELECT source_id FROM inbox_events WHERE event_type='response_submitted' "
                "GROUP BY source_id HAVING count(*)!=1").fetchall()
            self.assertEqual(duplicates, [])

    def test_transport_ack_does_not_handle_followups(self):
        from qorqut.transport.mcp_presentation import present
        signoff = self.posted(self.worker)
        result = self.ok(self.submit(signoff,notes='Get screenshots and check billing.'))
        submission = self.read_submission(signoff)
        event = self.item(signoff['id'])
        ack = self.ok(self.app.invoke(self.worker,'inbox_acknowledge',{'scope':'global','event_ids':[event['id']],
            'note_refs':[{'event_id':event['id'],'message_id':result['signoff']['decision']['message_id']}]}, {'idempotency_key':new_id()}))
        self.assertEqual((ack['acknowledged'],ack['still_pending']),([],[{'event_id':self.event_id(event),
            'reason':'an owner response stays until signoffs_submission_handle'}]))
        with self.db.read() as uow:
            received = uow.connection.execute('SELECT acknowledged_at,outcome FROM inbox_deliveries WHERE event_id=? AND agent_id=?',
                                               (self.event_id(event),self.worker.principal_id)).fetchone()
            self.assertIsNone(received['acknowledged_at'])
            self.assertIsNotNone(received['outcome'])
        self.assertEqual(self.item(signoff['id'])['submission_id'],submission['id'])
        claim = self.ok(self.handle_op('claim',signoff,submission,handler_version='test-v1'))['submission']
        generation = claim['processing']['generation']
        resolved = self.ok(self.handle_op('resolve',signoff,submission,generation=generation,clauses=[
            {'kind':'request','text':'Get screenshots'},{'kind':'request','text':'Check billing'}]))['submission']
        clauses = resolved['processing']['clauses']
        partial = self.handle_op('handle',signoff,submission,generation=generation,dispositions=[
            {'clause_id':clauses[0]['id'],'kind':'tracked','ref':{'type':'task','id':'work'}}])
        self.assertEqual(partial.error['code'],'submission_unresolved')
        with self.db.transaction() as uow:
            uow.connection.execute('UPDATE installation SET management_coordinator_id=? WHERE id=?',(self.worker.principal_id,'service'))
        dispositions = []
        for clause in clauses:
            tracked = self.ok(self.handle_op('track',signoff,submission,generation=generation,clause_id=clause['id'],
                title=clause['text'],evidence_key='test:'+clause['id'],evidence_requirement='Verified result',
                next_check_at='2030-01-01T00:00:00.000000Z'))
            receipt = present('signoffs_submission_track', {'status':'ok','data':tracked})['data']
            dispositions.append({'clause_id':clause['id'],'kind':'tracked',
                                 'ref':{'type':'task','id':receipt['followup']['task_id']}})
        altered = self.handle_op('handle',signoff,submission,generation=generation,
            dispositions=[{**dispositions[0], 'reason':'extra'}, dispositions[1]])
        self.assertEqual(altered.error['code'], 'submission_unresolved')
        self.assertIn(clauses[0]['id'] + ': kind/ref:', altered.error['message'])
        self.assertIn('followup.task_id', altered.error['message'])
        self.assertEqual(self.read_submission(signoff)['processing']['dispositions'], dispositions)
        self.ok(self.handle_op('handle',signoff,submission,generation=generation,dispositions=dispositions))
        self.assertFalse(any(item['id']==event['id'] for item in plain(self.inbox_result().data)['items']))

    def public(self, identity):
        """The six characters the inbox and signoffs_get show in place of this record's internal id."""
        with self.db.transaction() as uow:
            return public_ids.public_id(uow.connection,'record',identity)

    def test_inbox_public_ids_claim_resolve_track_and_handle_the_submission(self):
        signoff = self.posted(self.worker)
        result = self.ok(self.submit(signoff,notes='Send the signed lease to the owner.'))
        submission = self.read_submission(signoff)
        event = self.item(signoff['id'])
        # What an agent reads is what it may send back: these are exactly the six characters the transport puts in
        # place of the internal ids it shows (its own naming pool), and every handling operation below takes them.
        named = {'signoff_id':self.public(signoff['id']),'submission_id':self.public(submission['id'])}
        self.assertTrue(public_ids.is_public(named['submission_id']))
        self.assertEqual(host_public_ids.names(self.db,[('record',submission['id'])]),
                         {submission['id']:named['submission_id']})
        read = self.ok(self.app.invoke(self.worker,'signoffs_get',{'scope':'global',**named}))
        self.assertEqual(read['submission']['id'],submission['id'])

        def run(name, **args):
            return self.ok(self.app.invoke(self.worker,'signoffs_submission_'+name,{'scope':'global',**named,**args},
                                           {'idempotency_key':new_id()}))

        # Acknowledging the event does not clear the owner's response, and the result says so instead of listing it.
        ack = self.ok(self.app.invoke(self.worker,'inbox_acknowledge',{'scope':'global','event_ids':[event['id']],
            'note_refs':[{'event_id':event['id'],'message_id':result['signoff']['decision']['message_id']}]},
            {'idempotency_key':new_id()}))
        self.assertEqual((ack['acknowledged'],[entry['event_id'] for entry in ack['still_pending']]),([],[self.event_id(event)]))
        claim = run('claim',handler_version='public-ids-v1')['submission']
        generation = claim['processing']['generation']
        self.assertEqual((claim['id'],claim['processing']['generation']),(submission['id'],1))
        clause = run('resolve',generation=generation,
            clauses=[{'kind':'request','text':'Send the signed lease'}])['submission']['processing']['clauses'][0]
        with self.db.transaction() as uow:
            uow.connection.execute('UPDATE installation SET management_coordinator_id=? WHERE id=?',(self.worker.principal_id,'service'))
        tracked = run('track',generation=generation,clause_id=clause['id'],title=clause['text'],
            evidence_key='public:'+clause['id'],evidence_requirement='Verified result',next_check_at='2030-01-01T00:00:00.000000Z')
        handled = run('handle',generation=generation,dispositions=[{'clause_id':clause['id'],'kind':'tracked',
            'ref':{'type':'task','id':tracked['task']['id']}}])['submission']
        self.assertEqual(handled['processing']['status'],'handled')
        # Handled by the operations, not by the acknowledgement: now the same call clears it.
        cleared = self.ok(self.app.invoke(self.worker,'inbox_acknowledge',{'scope':'global','event_ids':[event['id']]},
            {'idempotency_key':new_id()}))
        self.assertEqual(cleared['acknowledged'],[self.event_id(event)])
        self.assertNotIn('still_pending',cleared)

    def test_claim_takeover_fences_stale_handler_and_keeps_clause_ids(self):
        signoff = self.posted(self.worker)
        self.ok(self.submit(signoff,notes='A request'))
        submission = self.read_submission(signoff)
        self.signoffs.clock = lambda:'2030-01-01T00:00:00.000000Z'
        claim = self.ok(self.handle_op('claim',signoff,submission,handler_version='v1',lease_seconds=1))['submission']
        generation = claim['processing']['generation']
        clauses = [{'kind':'request','text':'A request'}]
        resolved = self.ok(self.handle_op('resolve',signoff,submission,generation=generation,clauses=clauses))['submission']
        live = self.handle_op('claim',signoff,submission,handler_version='v2')
        self.assertEqual(live.error['code'],'submission_claimed')
        self.signoffs.clock = lambda:'2030-01-01T00:00:02.000000Z'
        next_claim = self.ok(self.handle_op('claim',signoff,submission,handler_version='v2'))['submission']
        self.assertEqual(next_claim['processing']['generation'],generation+1)
        self.assertEqual(next_claim['processing']['clauses'],resolved['processing']['clauses'])
        stale = self.handle_op('handle',signoff,submission,generation=generation,dispositions=[])
        self.assertEqual(stale.error['code'],'stale_submission_claim')
        changed = self.handle_op('resolve',signoff,submission,generation=generation+1,clauses=[{'kind':'informational','text':'Ignore'}])
        self.assertEqual(changed.error['code'],'idempotency_conflict')

    def test_blank_ack_needs_no_task_or_reply(self):
        signoff = self.posted(self.worker)
        self.ok(self.submit(signoff))
        submission = self.read_submission(signoff)
        self.assertEqual(submission['processing']['status'],'handled')
        self.assertEqual(submission['processing']['clauses'],[])
        self.assertEqual(submission['processing']['dispositions'],[])
        with self.db.read() as uow:
            self.assertEqual(uow.connection.execute('SELECT count(*) FROM tasks').fetchone()[0],2)

    def answerable(self, key):
        signoff = self.posted(self.worker, key=key)
        self.ok(self.submit(signoff, notes='Which version is ready?'))
        submission = self.read_submission(signoff)
        claimed = self.ok(self.handle_op('claim', signoff, submission, handler_version='v1'))['submission']
        generation = claimed['processing']['generation']
        resolved = self.ok(self.handle_op('resolve', signoff, submission, generation=generation,
            clauses=[{'kind':'question','text':'Which version is ready?'}]))['submission']
        return signoff, submission, generation, resolved['processing']['clauses'][0]['id']

    def answer_with(self, source, target_id, reply_id, *, kind='signoff', ctx=None):
        signoff, submission, generation, clause_id = source
        return self.handle_op('handle', signoff, submission, ctx=ctx, generation=generation, dispositions=[{
            'clause_id':clause_id, 'kind':'answered', 'ref':{'type':kind,'id':target_id}, 'reply_id':reply_id}])

    def answer_note(self, signoff, *, ctx=None, **extra):
        return self.ok(self.app.invoke(ctx or self.worker, 'signoffs_comment', {
            'scope':'global', 'signoff_id':signoff['id'], 'text':'Version two is ready.', **extra},
            {'idempotency_key':new_id()}))['note']

    def test_submission_tools_explain_their_distinct_steps_and_disposition_fields(self):
        from qorqut.transport.mcp import tool_schema
        names = ['signoffs_submission_' + step for step in ('claim', 'resolve', 'handle', 'block')]
        descriptions = [self.app.registry.get(name).description for name in names]
        self.assertEqual(len(set(descriptions)), 4)
        self.assertTrue(all('never grants execution authority' in text for text in descriptions))
        self.assertIn('signoffs_submission_track', descriptions[2])
        self.assertIn('identical ordered kind and text', descriptions[1])
        self.assertIn('not into resolve', descriptions[1])
        self.assertIn('authorization failure stops validation', descriptions[2])
        schema = tool_schema(self.app.registry, names[2])['properties']['dispositions']['items']
        self.assertEqual(set(schema['required']), {'clause_id', 'kind'})
        fields = {field: item['description'] for field, item in schema['properties'].items()}
        self.assertIn('signoffs_submission_track', fields['kind'])
        self.assertIn('followup.task_id', fields['ref'])
        self.assertIn('pending', fields['ref'])
        self.assertIn('owner-visible', fields['reply_id'])
        self.assertIn('informational', fields['reason'])

    def test_handle_reports_all_bad_clauses_without_writing_any_disposition(self):
        signoff = self.posted(self.worker)
        self.ok(self.submit(signoff, notes='Synthetic mixed intake.'))
        submission = self.read_submission(signoff)
        claim = self.ok(self.handle_op('claim', signoff, submission, handler_version='v1'))['submission']
        generation = claim['processing']['generation']
        kinds = ['question', 'request', 'question', 'request', 'informational', 'question', 'question', 'request']
        resolved = self.ok(self.handle_op('resolve', signoff, submission, generation=generation,
            clauses=[{'kind':kind, 'text':'Private point ' + str(i)} for i,kind in enumerate(kinds)]))['submission']
        ids = [c['id'] for c in resolved['processing']['clauses']]
        ref = {'type':'signoff', 'id':signoff['id']}
        # A pre-existing Task, a missing ref, an owner note and the original card itself are not proof.
        dispositions = [
            {'kind':'answered', 'reply_id':new_id()},
            {'kind':'tracked', 'ref':{'type':'task', 'id':'work'}},
            {'kind':'answered', 'ref':ref, 'reply_id':submission['decision']['message_id']},
            {'kind':'no_action', 'reason':'Trying to skip this request'},
            {'kind':'no_action', 'ref':ref},
            {'kind':'answered', 'ref':ref},
            {'kind':'answered', 'ref':ref, 'reply_id':signoff['id']},
            {'kind':'waiting', 'ref':ref},
        ]
        denied = self.handle_op('handle', signoff, submission, generation=generation,
            dispositions=[dict(d, clause_id=i) for i,d in zip(ids, dispositions)][::-1])
        self.assertEqual(denied.error['code'], 'submission_unresolved')
        message = denied.error['message']
        self.assertNotIn('Private point', message)
        for identity, remedy in zip(ids, ('ref: link the Task or Signoff', 'kind=tracked needs a bound Task ref',
                'reply_id: link an owner-visible agent answer', 'kind: no_action', 'reason: explain why',
                'reply_id: supply the exact', 'reply_id: the source card itself', 'ref.id: use a different pending')):
            self.assertIn('Clause ' + identity + ': ' + remedy, message)
        self.assertIn('signoffs_submission_track first', message)
        self.assertIn('ref: omit it for no_action', message)
        self.assertEqual(self.read_submission(signoff)['processing'], resolved['processing'])
        self.assertEqual(self.item(signoff['id'])['submission_status'], 'processing')

    def test_handle_accounting_errors_and_malformed_fields_use_the_right_positions(self):
        source = self.answerable('bad-input')
        signoff, submission, generation, clause_id = source
        def handle(*rows):
            return self.handle_op('handle', signoff, submission, generation=generation, dispositions=list(rows))
        missing = handle({'clause_id':'not-from-this-submission', 'kind':'answered'})
        self.assertIn(clause_id + ': clause_id: add the missing disposition', missing.error['message'])
        self.assertIn('indexes 0 (zero-based): unknown clause_id', missing.error['message'])
        self.assertNotIn('not-from-this-submission', missing.error['message'])
        row = {'clause_id':clause_id, 'kind':'answered'}
        self.assertIn(clause_id + ': clause_id: remove duplicates', handle(row, row).error['message'])
        malformed = handle({'clause_id':clause_id}, {'kind':'answered', 'ref':{'type':'task'}})
        self.assertEqual(malformed.error['code'], 'validation_error')
        self.assertEqual(set(malformed.error['field_errors']), {'dispositions.0', 'dispositions.1', 'dispositions.1.ref'})
        self.assertIn('field_errors', malformed.error['message'])
        missing_ref = handle(row).error['message']
        self.assertIn('ref: link the Task or Signoff', missing_ref)
        self.assertNotIn('tracked', missing_ref)
        note = self.answer_note(signoff)
        self.ok(self.answer_with(source, signoff['id'], note['id']))

    def test_waiting_and_informational_dispositions_need_different_fields(self):
        signoff = self.posted(self.worker)
        self.ok(self.submit(signoff, notes='FYI only. Ask about the due date.'))
        submission = self.read_submission(signoff)
        claim = self.ok(self.handle_op('claim', signoff, submission, handler_version='v1'))['submission']
        generation = claim['processing']['generation']
        resolved = self.ok(self.handle_op('resolve', signoff, submission, generation=generation, clauses=[
            {'kind':'informational', 'text':'FYI'}, {'kind':'request', 'text':'Ask about the due date'}]))['submission']
        info, request = resolved['processing']['clauses']
        rows = [{'clause_id':info['id'], 'kind':'no_action'},
                {'clause_id':request['id'], 'kind':'waiting', 'ref':{'type':'task', 'id':'work'}}]
        denied = self.handle_op('handle', signoff, submission, generation=generation, dispositions=rows)
        self.assertIn(info['id'] + ': reason:', denied.error['message'])
        self.assertIn(request['id'] + ': ref: link a different pending Signoff', denied.error['message'])
        card = self.posted(self.worker, key='due-date', form={'kind':'question'})
        rows[0]['reason'] = 'For information only'
        rows[1]['ref'] = {'type':'signoff', 'id':card['id']}
        handled = self.ok(self.handle_op('handle', signoff, submission, generation=generation, dispositions=rows))
        self.assertEqual(handled['submission']['processing']['dispositions'], rows)

    def test_repeated_bad_clause_guidance_fits_in_a_short_error_response(self):
        signoff = self.posted(self.worker)
        self.ok(self.submit(signoff, notes='Many questions'))
        submission = self.read_submission(signoff)
        claim = self.ok(self.handle_op('claim', signoff, submission, handler_version='v1'))['submission']
        generation = claim['processing']['generation']
        resolved = self.ok(self.handle_op('resolve', signoff, submission, generation=generation,
            clauses=[{'kind':'question','text':f'Question {i}'} for i in range(100)]))['submission']
        ids = [c['id'] for c in resolved['processing']['clauses']]
        bad = self.handle_op('handle', signoff, submission, generation=generation,
            dispositions=[{'clause_id':identity, 'kind':'answered'} for identity in ids])
        self.assertEqual(bad.error['code'], 'validation_error')
        self.assertEqual(bad.error['message'].count('ref: link'), 1)
        self.assertIn('supply the exact owner-visible reply_id', bad.error['message'][:300])
        self.assertLess(len(json.dumps(bad.to_dict())), 10000)
        for identity in ids:
            self.assertIn(identity + (', ' if identity != ids[-1] else ')'), bad.error['message'])

    def test_unreadable_task_is_not_an_argument_error_or_evidence(self):
        source = self.answerable('inaccessible-task')
        self.policy.modes['tasks_get'] = 'deny'
        rejected = self.answer_with(source, 'work', new_id(), kind='task')
        self.assertEqual(rejected.error['code'], 'policy_denied')
        self.assertIn(source[3] + ': ref: check access', rejected.error['message'])
        self.assertEqual(self.read_submission(source[0])['processing']['status'], 'processing')

    def test_agent_note_on_same_or_another_card_answers(self):
        for where in ('same', 'other'):
            with self.subTest(where=where):
                source = self.answerable('source-' + where)
                target = source[0] if where=='same' else self.posted(self.worker, key='target-other')
                note = self.answer_note(target)
                if where=='other':
                    wrong = self.posted(self.worker, key='wrong-card')
                    denied = self.answer_with(source, wrong['id'], note['id'])
                    self.assertEqual(denied.error['code'], 'validation_error')
                    self.assertIn(source[3] + ': reply_id: link an owner-visible agent answer on ref', denied.error['message'])
                handled = self.ok(self.answer_with(source, target['id'], note['id']))['submission']
                self.assertEqual(handled['processing']['status'], 'handled')

    def test_one_to_read_card_answers_two_submissions_with_public_ids(self):
        self.signoffs.clock = lambda:'2030-01-01T00:00:00.000000Z'
        sources = [self.answerable('source-one'), self.answerable('source-two')]
        self.signoffs.clock = lambda:'2030-01-01T00:00:01.000000Z'
        card = self.posted(self.worker, key='completed-work')
        public_id = self.public(card['id'])
        for source, target, reply in ((sources[0], public_id, public_id), (sources[1], card['id'], public_id)):
            handled = self.ok(self.answer_with(source, target, reply))['submission']
            self.assertEqual(handled['processing']['status'], 'handled')
            self.assertEqual(handled['processing']['dispositions'][0]['reply_id'], card['id'])

    def test_earlier_card_and_earlier_note_cannot_answer(self):
        self.signoffs.clock = lambda:'2030-01-01T00:00:00.000000Z'
        card = self.posted(self.worker, key='earlier-card')
        note = self.answer_note(card)
        self.signoffs.clock = lambda:'2030-01-01T00:00:01.000000Z'
        source = self.answerable('later-submission')
        for reply_id in (card['id'], note['id']):
            with self.subTest(reply_id=reply_id):
                denied = self.answer_with(source, card['id'], reply_id)
                self.assertEqual(denied.error['code'], 'validation_error')
        self.assertEqual(self.read_submission(source[0])['processing']['status'], 'processing')

    def test_equal_timestamp_note_and_card_are_allowed(self):
        self.signoffs.clock = lambda:'2030-01-01T00:00:00.000000Z'
        first, second = self.answerable('equal-note'), self.answerable('equal-card')
        card = self.posted(self.worker, key='equal-answer')
        note = self.answer_note(card)
        for source, reply_id in ((first, note['id']), (second, card['id'])):
            self.assertEqual(self.ok(self.answer_with(source, card['id'], reply_id))['submission']['processing']['status'], 'handled')

    def test_other_card_relayed_or_owner_note_cannot_answer(self):
        source = self.answerable('source-relayed')
        target = self.posted(self.worker, key='target-relayed')
        with self.db.transaction() as uow:
            uow.connection.execute('UPDATE installation SET management_coordinator_id=? WHERE id=?', (self.worker.principal_id,'service'))
        relay = self.answer_note(target, relay={'kind':'explicit_owner_statement','text':'Version two is ready.'})
        owner_response = self.ok(self.submit(target, notes='Version two is ready.'))
        owner_note = {'id':owner_response['signoff']['decision']['message_id']}
        for note in (relay, owner_note):
            with self.subTest(note=note['id']):
                denied = self.answer_with(source, target['id'], note['id'])
                self.assertEqual(denied.error['code'], 'validation_error')
        self.assertEqual(self.read_submission(source[0])['processing']['status'], 'processing')

    def test_original_or_ordinary_card_itself_cannot_answer(self):
        self.signoffs.clock = lambda:'2030-01-01T00:00:00.000000Z'
        source = self.answerable('source-card')
        ordinary = self.posted(self.worker, key='ordinary-card', form={'kind':'question'})
        for card in (source[0], ordinary):
            with self.subTest(card=card['id']):
                denied = self.answer_with(source, card['id'], card['id'])
                self.assertEqual(denied.error['code'], 'validation_error')
                self.assertIn(source[3] + ': reply_id:', denied.error['message'])
                self.assertIn('different to-read card', denied.error['message'])
        self.assertEqual(self.read_submission(source[0])['processing']['status'], 'processing')

    def test_to_read_card_from_a_non_agent_or_submitting_owner_cannot_answer(self):
        source = self.answerable('source-human')
        template = self.posted(self.worker, key='agent-template')
        human = new_id()
        cards = []
        with self.db.transaction() as uow:
            uow.repository('principals').insert({'id':human, 'kind':'human', 'display_name':'Another person'})
            repo = uow.repository('signoffs', project_id=None)
            for proposer in (human, self.owner):
                # Read-and-acknowledge creation is agent-only, so insert historical cards with human proposers.
                card = {**repo.get(template['id']), 'id':new_id(), 'proposer_principal_id':proposer,
                    'proposer_agent_id':None, 'request_key':None, 'updated_sequence':uow.next_sequence('signoffs')}
                cards.append(repo.insert(card))
        for card in cards:
            with self.subTest(proposer=card['proposer_principal_id']):
                denied = self.answer_with(source, card['id'], card['id'])
                self.assertEqual(denied.error['code'], 'validation_error')
        self.assertEqual(self.read_submission(source[0])['processing']['status'], 'processing')

    def test_answer_must_reference_a_card_the_handler_can_see(self):
        source = self.answerable('source-visible')
        project_ctx = replace(self.worker, project_id=self.project, review_project_id=self.project)
        card = self.ok(self.app.invoke(project_ctx, 'signoffs_input_create', {
            'scope':'project', 'request_key':'project-answer',
            'form':{'title':'Completed work', 'explanation':'Done.', 'kind':'acknowledge', 'selection_mode':'none'},
            'report_task':{'id':'project-work', 'project_id':self.project}}, {'idempotency_key':new_id()}))['signoff']
        note = self.ok(self.app.invoke(project_ctx, 'signoffs_comment', {
            'scope':'project', 'signoff_id':card['id'], 'text':'Version two is ready.'}, {'idempotency_key':new_id()}))['note']
        limited = replace(self.worker, allowed_project_ids=frozenset())
        for reply_id in (card['id'], note['id']):
            with self.subTest(reply_id=reply_id):
                denied = self.answer_with(source, card['id'], reply_id, ctx=limited)
                self.assertEqual(denied.status, 'error')
        self.assertEqual(self.read_submission(source[0])['processing']['status'], 'processing')
        self.assertEqual(self.ok(self.answer_with(source, card['id'], note['id']))['submission']['processing']['status'], 'handled')

    def test_owner_visible_agent_task_comment_still_answers(self):
        source = self.answerable('source-task')
        self.ok(self.app.invoke(self.worker, 'tasks_comment', {
            'scope':'global', 'task_id':'work', 'text':'Version two is ready.', 'for_owner':True},
            {'idempotency_key':new_id()}))
        with self.db.read() as uow:
            note = uow.connection.execute("SELECT id FROM thread_messages WHERE project_id IS NULL AND item_type='task' "
                "AND item_id='work' AND kind='comment' AND body=?", ('Version two is ready.',)).fetchone()
        self.assertIsNotNone(note)
        self.assertEqual(self.ok(self.answer_with(source, 'work', note['id'], kind='task'))['submission']['processing']['status'], 'handled')

    def test_relayed_owner_question_cannot_count_as_its_answer(self):
        signoff = self.posted(self.worker)
        self.ok(self.submit(signoff,notes='Which version is ready?'))
        submission = self.read_submission(signoff)
        with self.db.transaction() as uow:
            uow.connection.execute('UPDATE installation SET management_coordinator_id=? WHERE id=?',(self.worker.principal_id,'service'))
        claim = self.ok(self.handle_op('claim',signoff,submission,handler_version='v1'))['submission']
        generation = claim['processing']['generation']
        resolved = self.ok(self.handle_op('resolve',signoff,submission,generation=generation,
            clauses=[{'kind':'question','text':'Which version is ready?'}]))['submission']
        note = self.ok(self.app.invoke(self.worker,'signoffs_comment',{'scope':'global','signoff_id':signoff['id'],
            'text':'Which version is ready?', 'relay':{'kind':'explicit_owner_statement','text':'Which version is ready?'}},
            {'idempotency_key':new_id()}))['note']
        denied = self.handle_op('handle',signoff,submission,generation=generation,dispositions=[{
            'clause_id':resolved['processing']['clauses'][0]['id'],'kind':'answered',
            'ref':{'type':'signoff','id':signoff['id']},'reply_id':note['id']}])
        self.assertEqual(denied.error['code'],'validation_error')
        self.assertEqual(self.read_submission(signoff)['processing']['status'],'processing')

    def test_answered_disposition_takes_the_public_reply_id_and_refuses_a_wrong_one(self):
        signoff = self.posted(self.worker)
        result = self.ok(self.submit(signoff,notes='Which version is ready?'))
        submission = self.read_submission(signoff)
        claim = self.ok(self.handle_op('claim',signoff,submission,handler_version='v1'))['submission']
        generation = claim['processing']['generation']
        clause = self.ok(self.handle_op('resolve',signoff,submission,generation=generation,
            clauses=[{'kind':'question','text':'Which version is ready?'}]))['submission']['processing']['clauses'][0]
        reply = self.ok(self.app.invoke(self.worker,'signoffs_comment',{'scope':'global','signoff_id':signoff['id'],
            'text':'Version two is ready.'},{'idempotency_key':new_id()}))['note']

        def answer(reply_id):
            return self.handle_op('handle',signoff,submission,generation=generation,dispositions=[{
                'clause_id':clause['id'],'kind':'answered','ref':{'type':'signoff','id':signoff['id']},
                'reply_id':reply_id}])

        # The owner's own note is a stored note of this card and still no answer to it.
        wrong = answer(self.public(result['signoff']['decision']['message_id']))
        self.assertEqual(wrong.error['code'],'validation_error')
        handled = self.ok(answer(self.public(reply['id'])))['submission']
        self.assertEqual(handled['processing']['status'],'handled')
        self.assertEqual(handled['processing']['dispositions'][0]['reply_id'],reply['id'])

    def test_private_ledgers_are_explicitly_excluded_from_general_history(self):
        from qorqut.operations_history.catalog import catalog
        from qorqut_operations.history_exports import PRIVATE_EXCLUDED
        value = catalog()
        for name in ('signoff_submissions','signoff_submission_state','owner_authority_rollout',
                'owner_authority_scopes','owner_authority_grants','owner_authority_effects',
                'task_outcomes','task_outcome_evidence','signoff_submission_tasks'):
            self.assertEqual(value.classifications[name][1].kind,PRIVATE_EXCLUDED)
            self.assertNotIn(name,value.exports)

    def test_full_detail_replays_the_original_claim_without_advancing_the_generation(self):
        from qorqut.transport.mcp_presentation import present, split_detail
        signoff = self.posted(self.worker)
        self.ok(self.submit(signoff, notes="Please check the deadline."))
        submission = self.read_submission(signoff)
        key = new_id()
        name = "signoffs_submission_claim"

        def replay(detail):
            args, detail = split_detail(name, {"response_detail": detail, "handler_version": "v1"})
            result = self.handle_op("claim", signoff, submission, key=key, **args)
            self.assertEqual(result.status, "ok", result.error)
            return present(name, result.to_dict(), detail)["data"]["submission"]

        compact = replay("compact")
        full = replay("full")
        self.assertNotIn("proposal", compact)
        self.assertIn("preview_json", full["proposal"])
        self.assertEqual(compact["payload"], full["payload"])
        self.assertEqual(compact["processing"]["generation"], full["processing"]["generation"])
        self.assertEqual(self.read_submission(signoff)["processing"]["generation"], 1)

    def test_handling_receipt_rechecks_access_and_delivery(self):
        signoff = self.posted(self.worker)
        self.ok(self.submit(signoff,notes='Private owner request'))
        submission = self.read_submission(signoff)
        key = new_id()
        self.ok(self.handle_op('claim',signoff,submission,key=key,handler_version='v1'))
        self.policy.modes['signoffs_get'] = 'deny'
        denied = self.handle_op('claim',signoff,submission,key=key,handler_version='v1')
        self.assertEqual(denied.error['code'],'policy_denied')
        self.policy.modes.clear()
        # Simulate an administrator removing this recipient independently of normal finalizers.
        with closing(sqlite3.connect(self.root/'state.sqlite')) as connection, connection:
            connection.execute('DELETE FROM inbox_deliveries WHERE agent_id=? AND event_id=?',
                (self.worker.principal_id,submission['processing']['event_id']))
        denied = self.handle_op('claim',signoff,submission,key=key,handler_version='v1')
        self.assertEqual(denied.error['code'],'forbidden')

    def test_same_key_different_blank_body_conflicts(self):
        signoff = self.posted(self.worker)
        key = new_id()
        self.ok(self.submit(signoff,key,notes=''))
        changed = self.submit(signoff,key,notes=' ')
        self.assertEqual(changed.error['code'],'idempotency_conflict')

    def test_agent_comment_is_not_promoted_to_owner_submission(self):
        signoff = self.posted(self.worker)
        peer = self.agent('global-worker')
        self.ok(self.app.invoke(peer,'signoffs_comment',{'scope':'global','signoff_id':signoff['id'],
            'text':'The owner said yes'}, {'idempotency_key':new_id()}))
        with self.db.read() as uow:
            self.assertEqual(uow.connection.execute('SELECT count(*) FROM signoff_submissions').fetchone()[0],0)

    def test_new_coordinator_receives_original_event_not_a_second_copy(self):
        signoff = self.posted(self.worker)
        self.ok(self.submit(signoff,notes='A fresh request'))
        event = self.item(signoff['id'])
        replacement = self.agent('global-worker')
        with self.db.transaction() as uow:
            uow.connection.execute("UPDATE agent_profiles SET profile_json=json_set(profile_json,'$.role.id','ordubashy') WHERE agent_id=?",(replacement.principal_id,))
            uow.connection.execute('UPDATE installation SET management_coordinator_id=? WHERE id=?',(replacement.principal_id,'service'))
        with self.db.transaction():
            pass
        with self.db.read() as uow:
            ids = [r[0] for r in uow.connection.execute('SELECT event_id FROM inbox_deliveries WHERE agent_id=?',(replacement.principal_id,))]
            self.assertEqual(ids,[self.event_id(event)])
            self.assertEqual(uow.connection.execute("SELECT count(*) FROM inbox_events WHERE source_id=? AND event_type='response_submitted'",(signoff['id'],)).fetchone()[0],1)

    def test_unaddressed_agent_cannot_claim(self):
        signoff = self.posted(self.worker)
        self.ok(self.submit(signoff,notes='Request'))
        submission = self.read_submission(signoff)
        peer = self.agent('global-worker')
        # Fixture's resolver is made aware of the separate authenticated agent.
        original = self.policy.context_for
        self.policy.context_for = lambda principal_id,**kwargs: replace(peer,project_id=kwargs.get('project_id')) if principal_id==peer.principal_id else original(principal_id,**kwargs)
        denied = self.handle_op('claim',signoff,submission,ctx=peer,handler_version='v1')
        self.assertEqual(denied.error['code'],'forbidden')

    # -- the owner's reply brings back the Task the card is linked to ------------------------------------------------

    def add_task(self, identity, status, *, project=None, snoozed_until=None, archived=0, title='Deferred work'):
        key = {'id': identity, 'title': title, 'status': status, 'created_by': self.owner, 'archived': archived}
        if snoozed_until:
            key.update(snoozed_until=snoozed_until, snooze_generation=1)
        with self.db.transaction() as uow:
            uow.repository('tasks', project_id=project).insert(key)

    def task_row(self, identity, project=None):
        with self.db.read() as uow:
            return dict(uow.connection.execute('SELECT * FROM tasks WHERE project_id IS ? AND id=?',
                                               (project, identity)).fetchone())

    def thread(self, identity, project=None):
        with self.db.read() as uow:
            return [row[0] for row in uow.connection.execute(
                'SELECT body FROM thread_messages WHERE project_id IS ? AND item_type=? AND item_id=? ORDER BY created_at,id',
                (project, 'task', identity))]

    def linked(self, identity, *, project=None, **form):
        """A card created through the real path, waiting on one Task; ``source`` is the Task's own project."""
        source = {'type': 'task', 'id': identity, 'project_id': project}
        return self.invoke('signoffs_input_create', {'request_key': identity, 'form': {**self.form, **form},
                                                     'source': source}, project=project)['signoff']

    def link(self, signoff_id, identity, *, project=None):
        """A source link, written directly: a read-and-acknowledge card cannot be given one through the operation."""
        with self.db.transaction() as uow:
            uow.connection.execute('INSERT INTO signoff_source_links(id,signoff_id,source_type,source_id,'
                'source_project_id,source_namespace,created_by,created_at) VALUES(?,?,?,?,?,?,?,?)',
                (new_id(), signoff_id, 'task', identity, project,
                 'global' if project is None else 'project:' + project, self.owner, STAMP))

    def assign(self, identity, agent):
        """The Task's assignee edge, written directly: the delivery of the wake's event is what this test reads."""
        with self.db.transaction() as uow:
            uow.connection.execute('INSERT INTO relationships(project_id,id,from_type,from_id,to_type,to_id,role,'
                'created_at,updated_at,created_by) VALUES(NULL,?,?,?,?,?,?,?,?,?)',
                (new_id(), 'task', identity, 'agent', agent.principal_id, 'assigned_to', STAMP, STAMP, self.owner))

    def test_the_owner_note_on_a_question_card_wakes_the_waiting_task(self):
        self.add_task('deferred', 'waiting', snoozed_until=FUTURE, title='Choose a route')
        agent = self.agent('global-worker')
        self.assign('deferred', agent)
        card = self.linked('deferred')
        before = self.task_row('deferred')
        self.ok(self.submit(card, notes='Ask for prices on both'))
        after = self.task_row('deferred')
        self.assertEqual((after['status'], after['snoozed_until']), ('open', None))
        self.assertEqual(after['revision'], before['revision'] + 1)
        thread = self.thread('deferred')
        self.assertIn('Woken: the owner replied on card "Choose a date".', thread)
        # The Task's own account of the change, as any other Task write records it.
        self.assertIn('State changed from waiting to open. Snooze cleared.', thread)
        # The Task's usual event reaches its assignee, and both lines are recorded as the owner's act, not an agent's.
        with self.db.read() as uow:
            event = dict(uow.connection.execute("SELECT event_type,actor_id FROM inbox_events "
                "WHERE source_type='tasks' AND source_id='deferred'").fetchone())
            delivered = [row[0] for row in uow.connection.execute('SELECT d.agent_id FROM inbox_deliveries d '
                "JOIN inbox_events e ON e.id=d.event_id WHERE e.source_type='tasks' AND e.source_id='deferred'")]
            recorders = {row[0] for row in uow.connection.execute("SELECT recorder_id FROM thread_messages "
                "WHERE item_type='task' AND item_id='deferred'")}
        self.assertEqual(event, {'event_type': 'updated', 'actor_id': self.owner})
        self.assertEqual(delivered, [agent.principal_id])
        self.assertEqual(recorders, {self.owner})

    def test_the_owner_choice_alone_wakes_the_task(self):
        self.add_task('deferred', 'waiting', snoozed_until=FUTURE)
        card = self.linked('deferred', selection_mode='single', notes_required=False,
            choices=[{'id': 'fast', 'label': 'Fast', 'explanation': 'Accept the first quote.'},
                     {'id': 'cheap', 'label': 'Cheap', 'explanation': 'Wait for the cheapest quote.'}])
        self.ok(self.submit(card, selected_choices=['fast']))
        after = self.task_row('deferred')
        self.assertEqual((after['status'], after['snoozed_until']), ('open', None))

    def test_the_owner_comment_on_the_card_wakes_the_task(self):
        self.add_task('deferred', 'waiting', snoozed_until=FUTURE)
        card = self.linked('deferred')
        # ``signoffs_comment``'s own capture: a comment is a submission as a response is.
        with self.db.transaction() as uow:
            self.signoffs.submissions.capture(self.ctx, self.signoffs._row(self.ctx, card['id'], uow),
                {'text': 'Ask for prices on both', 'refs': []}, {'kind': 'comment', 'message_id': new_id()}, uow, kind='comment')
        after = self.task_row('deferred')
        self.assertEqual((after['status'], after['snoozed_until']), ('open', None))

    def test_a_blank_acknowledgement_wakes_nothing(self):
        self.add_task('deferred', 'waiting', snoozed_until=FUTURE)
        card = self.posted(self.worker)
        self.link(card['id'], 'deferred')
        before = self.task_row('deferred')
        self.ok(self.respond(card))
        after = self.task_row('deferred')
        self.assertEqual((after['status'], after['snoozed_until'], after['revision']),
                         (before['status'], before['snoozed_until'], before['revision']))
        self.assertEqual(self.thread('deferred'), [])

    def test_only_a_waiting_or_snoozed_task_changes(self):
        states = {'waiting-clear': ('waiting', None), 'working-snoozed': ('working', FUTURE),
                  'open-snoozed': ('open', FUTURE), 'open-clear': ('open', None), 'blocked-snoozed': ('blocked', FUTURE),
                  'needs-input-snoozed': ('needs_input', FUTURE), 'done-snoozed': ('done', FUTURE)}
        for identity, (status, snoozed_until) in states.items():
            self.add_task(identity, status, snoozed_until=snoozed_until)
        self.add_task('archived-snoozed', 'waiting', snoozed_until=FUTURE, archived=1)
        card = self.linked('waiting-clear')
        for identity in [*states, 'archived-snoozed']:
            if identity != 'waiting-clear':
                self.link(card['id'], identity)
        before = {identity: self.task_row(identity) for identity in [*states, 'archived-snoozed']}
        self.ok(self.submit(card, notes='Ask for prices on both'))
        after = {identity: self.task_row(identity) for identity in [*states, 'archived-snoozed']}
        # A waiting Task comes back even without a snooze; a snoozed open or working one gives up only its snooze.
        self.assertEqual((after['waiting-clear']['status'], after['waiting-clear']['snoozed_until']), ('open', None))
        self.assertEqual((after['working-snoozed']['status'], after['working-snoozed']['snoozed_until']), ('working', None))
        self.assertEqual((after['open-snoozed']['status'], after['open-snoozed']['snoozed_until']), ('open', None))
        # Only the snooze is cleared: no state sentence, and no write at all for an open Task that is not snoozed.
        self.assertEqual(sorted(self.thread('working-snoozed')), ['Snooze cleared.', 'Woken: the owner replied on card "Choose a date".'])
        for identity in ('open-clear', 'blocked-snoozed', 'needs-input-snoozed', 'done-snoozed', 'archived-snoozed'):
            self.assertEqual(after[identity], before[identity], identity)
        self.assertEqual(self.thread('open-clear'), [])

    def test_a_task_in_another_project_is_woken_in_its_own_project(self):
        other = new_id()
        with self.db.transaction() as uow:
            uow.repository('projects').insert({'id': other, 'name': 'Other project', 'slug': 'other', 'workspace': 'other'})
        self.add_task('other-work', 'waiting', project=other, snoozed_until=FUTURE)
        self.add_task('here-work', 'waiting', project=self.project, snoozed_until=FUTURE)
        owner = replace(self.ctx, allowed_project_ids=frozenset({self.project, other}))
        created = self.app.invoke(owner, 'signoffs_input_create', {'scope': 'global', 'request_key': 'cross-project',
            'form': self.form, 'source': {'type': 'task', 'id': 'other-work', 'project_id': other}},
            {'idempotency_key': new_id()})
        self.assertEqual(created.status, 'ok', created.error)
        card = plain(created.data)['signoff']
        # The owner answers with the scope the owner really has: every active project, the card's and the Task's.
        result = self.signoffs.respond(owner, card['id'], proposal_revision=card['proposal_revision'],
            payload_hash=card['payload_hash'], expected_status_revision=card['status_revision'],
            idempotency_key=new_id(), notes='Ask for prices on both')
        self.assertEqual(result.status, 'ok', result.error)
        woken, untouched = self.task_row('other-work', other), self.task_row('here-work', self.project)
        self.assertEqual((woken['status'], woken['snoozed_until']), ('open', None))
        self.assertIn('Woken: the owner replied on card "Choose a date".', self.thread('other-work', other))
        self.assertEqual((untouched['status'], untouched['snoozed_until']), ('waiting', FUTURE))

    def test_replaying_the_same_response_writes_no_second_wake(self):
        self.add_task('deferred', 'waiting', snoozed_until=FUTURE)
        card = self.linked('deferred')
        key = new_id()
        self.ok(self.submit(card, key, notes='Ask for prices on both'))
        woken = self.task_row('deferred')
        replay = self.ok(self.submit(card, key, notes='Ask for prices on both'))
        self.assertTrue(replay['replayed'])
        self.assertEqual(self.task_row('deferred')['revision'], woken['revision'])
        self.assertEqual(len(self.thread('deferred')), 2)

    def test_a_refused_wake_never_fails_the_owner_reply(self):
        self.add_task('deferred', 'waiting', snoozed_until=FUTURE)
        card = self.linked('deferred')
        self.policy.modes['tasks_update'] = 'deny'
        self.ok(self.submit(card, notes='Ask for prices on both'))
        after = self.task_row('deferred')
        self.assertEqual((after['status'], after['snoozed_until']), ('waiting', FUTURE))

    def append(self, signoff, submission, clauses, ctx=None):
        with self.db.transaction() as uow:
            current, envelope = self.signoffs.submissions.context(ctx or self.worker,
                {'scope':'global','signoff_id':signoff['id'],'submission_id':submission['id']},uow)
            return self.signoffs.submissions.append_clauses(current,envelope,clauses,uow)

    def claimed(self, notes='Get screenshots and check billing.'):
        signoff = self.posted(self.worker)
        self.ok(self.submit(signoff,notes=notes))
        submission = self.read_submission(signoff)
        with self.db.transaction() as uow:
            uow.connection.execute('UPDATE installation SET management_coordinator_id=? WHERE id=?',(self.worker.principal_id,'service'))
        claim = self.ok(self.handle_op('claim',signoff,submission,handler_version='v1'))['submission']
        return signoff, submission, claim['processing']['generation']

    def track(self, signoff, submission, generation, clause):
        tracked = self.ok(self.handle_op('track',signoff,submission,generation=generation,clause_id=clause['id'],
            title=clause['text'],evidence_key='test:'+clause['id'],evidence_requirement='Verified result',
            next_check_at='2030-01-01T00:00:00.000000Z'))
        return {'clause_id':clause['id'],'kind':'tracked','ref':{'type':'task','id':tracked['task']['id']}}

    def records(self):
        with self.db.read() as uow:
            return {table:[dict(row) for row in uow.connection.execute('SELECT * FROM '+table+' ORDER BY rowid')]
                    for table in ('tasks','task_outcomes','signoff_submission_tasks')}

    def test_missed_clause_reopens_handled_submission_and_keeps_earlier_work(self):
        signoff, submission, generation = self.claimed()
        first = self.ok(self.handle_op('resolve',signoff,submission,generation=generation,
            clauses=[{'kind':'request','text':'Get screenshots'}]))['submission']['processing']['clauses'][0]
        disposition = self.track(signoff,submission,generation,first)
        # A transport receipt first, so handling acknowledges the delivery.
        event = self.item(signoff['id'])
        note = self.read_submission(signoff)['decision']['message_id']
        self.ok(self.app.invoke(self.worker,'inbox_acknowledge',{'scope':'global','event_ids':[event['id']],
            'note_refs':[{'event_id':event['id'],'message_id':note}]}, {'idempotency_key':new_id()}))
        self.ok(self.handle_op('handle',signoff,submission,generation=generation,dispositions=[disposition]))
        listed = lambda: [item['id'] for item in plain(self.inbox_result().data)['items']]
        self.assertNotIn(event['id'],listed())
        before = self.records()
        missed = {'kind':'request','text':'Check billing'}
        appended = self.append(signoff,submission,[missed])
        identity = submission['id']+':1'
        self.assertEqual(appended,[{**missed,'id':identity,'followup_key':identity}])
        state = self.read_submission(signoff)['processing']
        self.assertEqual((state['status'],state['generation'],state['handled_at'],state['claimed_by'],
            state['lease_until'],state['blocker']),('pending',generation,None,None,None,None))
        self.assertEqual(state['clauses'],[first,appended[0]])
        self.assertEqual(state['dispositions'],[disposition])
        self.assertEqual(self.records(),before)
        self.assertIn(event['id'],listed())
        with self.db.read() as uow:
            self.assertIsNotNone(uow.connection.execute('SELECT acknowledged_at FROM inbox_deliveries WHERE event_id=? '
                'AND agent_id=?',(self.event_id(event),self.worker.principal_id)).fetchone()[0])
        generation = self.ok(self.handle_op('claim',signoff,submission,handler_version='v2'))['submission']['processing']['generation']
        second = self.track(signoff,submission,generation,appended[0])
        handled = self.ok(self.handle_op('handle',signoff,submission,generation=generation,
            dispositions=[disposition,second]))['submission']
        self.assertEqual(handled['processing']['status'],'handled')
        after = self.records()
        self.assertEqual(len(after['tasks']),len(before['tasks'])+1)
        for table,rows in before.items():
            for row in rows:
                self.assertIn(row,after[table])

    def test_same_append_twice_adds_one_clause(self):
        signoff, submission, generation = self.claimed()
        self.ok(self.handle_op('resolve',signoff,submission,generation=generation,
            clauses=[{'kind':'request','text':'Get screenshots'}]))
        claim = self.read_submission(signoff)['processing']
        missed = [{'kind':'request','text':'Check billing'}]
        first = self.append(signoff,submission,missed)
        self.assertEqual(self.append(signoff,submission,missed),first)
        state = self.read_submission(signoff)['processing']
        self.assertEqual(len(state['clauses']),2)
        for name in ('status','claimed_by','lease_until','generation'):
            self.assertEqual(state[name],claim[name])

    def test_changed_earlier_disposition_is_refused_after_append(self):
        signoff, submission, generation = self.claimed()
        clause = self.ok(self.handle_op('resolve',signoff,submission,generation=generation,
            clauses=[{'kind':'informational','text':'Billing is monthly'}]))['submission']['processing']['clauses'][0]
        disposition = {'clause_id':clause['id'],'kind':'no_action','reason':'Context only'}
        self.ok(self.handle_op('handle',signoff,submission,generation=generation,dispositions=[disposition]))
        added = self.append(signoff,submission,[{'kind':'informational','text':'Screenshots are attached'}])[0]
        generation = self.ok(self.handle_op('claim',signoff,submission,handler_version='v2'))['submission']['processing']['generation']
        other = {'clause_id':added['id'],'kind':'no_action','reason':'Context only'}
        changed = self.handle_op('handle',signoff,submission,generation=generation,
            dispositions=[{**disposition,'reason':'Something else'},other])
        self.assertEqual(changed.error['code'],'idempotency_conflict')
        self.ok(self.handle_op('handle',signoff,submission,generation=generation,dispositions=[disposition,other]))

    def test_append_needs_the_live_claim(self):
        signoff, submission, generation = self.claimed()
        missed = [{'kind':'request','text':'Check billing'}]
        with self.db.transaction() as uow:
            current, stale = self.signoffs.submissions.context(self.worker,
                {'scope':'global','signoff_id':signoff['id'],'submission_id':submission['id']},uow)
        peer = self.agent('global-worker')
        with self.db.transaction() as uow:
            uow.connection.execute('UPDATE signoff_submission_state SET claimed_by=?,generation=generation+1 '
                                   'WHERE submission_id=?',(peer.principal_id,submission['id']))
        with self.assertRaises(DomainError) as refused, self.db.transaction() as uow:
            self.signoffs.submissions.append_clauses(current,stale,missed,uow)
        self.assertEqual(refused.exception.code,'stale_submission_claim')
        self.assertIsNone(self.read_submission(signoff)['processing']['clauses'])

    def test_append_stores_the_first_set_only_under_a_claim(self):
        signoff = self.posted(self.worker)
        self.ok(self.submit(signoff,notes='Check billing'))
        submission = self.read_submission(signoff)
        missed = [{'kind':'request','text':'Check billing'}]
        with self.assertRaises(DomainError) as refused:
            self.append(signoff,submission,missed)
        self.assertEqual(refused.exception.code,'stale_submission_claim')
        self.ok(self.handle_op('claim',signoff,submission,handler_version='v1'))
        with self.assertRaises(DomainError) as empty:
            self.append(signoff,submission,[])
        self.assertEqual(empty.exception.code,'validation_error')
        appended = self.append(signoff,submission,missed)
        self.assertEqual([clause['id'] for clause in appended],[submission['id']+':0'])
        self.assertEqual(self.read_submission(signoff)['processing']['clauses'],appended)

if __name__=='__main__':
    unittest.main()
