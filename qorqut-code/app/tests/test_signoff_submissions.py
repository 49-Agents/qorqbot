"""Canonical owner intake through the actual Signoff, inbox and handling operations."""
from contextlib import closing
from dataclasses import replace
import json
import sqlite3
import unittest

from qorqut.composition import public_ids as host_public_ids
from qorqut_operations.contracts import DomainError, new_id, plain
from qorqut_operations.records import public_ids
from qorqut_operations.storage.database import Database
import test_inbox_signoff_notes as inbox_fixture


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
            expected[signoff['id']] = self.item(signoff['id'])['id']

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
        signoff = self.posted(self.worker)
        result = self.ok(self.submit(signoff,notes='Get screenshots and check billing.'))
        submission = self.read_submission(signoff)
        event = self.item(signoff['id'])
        ack = self.ok(self.app.invoke(self.worker,'inbox_acknowledge',{'scope':'global','event_ids':[event['id']],
            'note_refs':[{'event_id':event['id'],'message_id':result['signoff']['decision']['message_id']}]}, {'idempotency_key':new_id()}))
        self.assertEqual((ack['acknowledged'],ack['still_pending']),([],[{'event_id':event['id'],
            'reason':'an owner response stays until signoffs_submission_handle'}]))
        with self.db.read() as uow:
            received = uow.connection.execute('SELECT acknowledged_at,outcome FROM inbox_deliveries WHERE event_id=? AND agent_id=?',
                                               (event['id'],self.worker.principal_id)).fetchone()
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
            dispositions.append({'clause_id':clause['id'],'kind':'tracked','ref':{'type':'task','id':tracked['task']['id']}})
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
        self.assertEqual((ack['acknowledged'],[entry['event_id'] for entry in ack['still_pending']]),([],[event['id']]))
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
        self.assertEqual(cleared['acknowledged'],[event['id']])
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
            self.assertEqual(ids,[event['id']])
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


if __name__=='__main__':
    unittest.main()
