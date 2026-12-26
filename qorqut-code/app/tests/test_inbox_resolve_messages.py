"""``inbox_resolve`` and the intake read for owner notes, private threads and direct chat. Synthetic data only."""
from types import SimpleNamespace as NS
import unittest

from qorqut.inbox.pending_replies import PendingReplies
from qorqut.native_chat import projection
from qorqut_operations.contracts import new_id
from qorqut_operations.signoffs.dependencies import dependency_ended

import test_inbox_resolve as fixture

AT, LATER = '2026-11-02T00:00:00.000000Z', '2026-11-02T01:00:00.000000Z'
NO_ASK = {'kind': 'information', 'text': 'No ask in this message'}


class OwnerMessageTests(unittest.TestCase):
    agent = fixture.InboxResolveTests.agent
    coordinator = fixture.InboxResolveTests.coordinator
    ok = fixture.InboxResolveTests.ok
    work = fixture.InboxResolveTests.work
    reply = fixture.InboxResolveTests.reply
    count = fixture.InboxResolveTests.count
    refused = fixture.InboxResolveTests.refused

    def setUp(self):
        fixture.InboxResolveTests.setUp(self)
        # The label of a note's Task is the Focus board's projection; the read authorization before it is the real one.
        self.app.attention = NS(legacy=NS(resolve=lambda ctx, source, uow: {**source, 'label': 'Example', 'project_slug': None}))

    # ----- helpers -------------------------------------------------------------------------------------------------

    def sql(self, statement, *values):
        with self.db.transaction() as uow:
            return uow.connection.execute(statement, values).lastrowid

    def one(self, statement, *values):
        with self.db.read() as uow:
            row = uow.connection.execute(statement, values).fetchone()
            return row and tuple(row)

    def event(self, source_type, source_id, event_type, project=None, to=None):
        event = self.sql('INSERT INTO inbox_events(project_id,source_type,source_id,actor_id,event_type,summary,visibility_json,'
                         "created_at) VALUES(?,?,?,?,?,'Example','{}',?)", project, source_type, source_id, self.owner, event_type, AT)
        self.sql('INSERT INTO inbox_deliveries(agent_id,event_id) VALUES(?,?)', (to or self.worker).principal_id, event)
        return event

    def note(self, identity, event, project=None, task='work', text='Please order the parts.'):
        self.sql('INSERT INTO thread_messages(project_id,id,item_type,item_id,kind,body,author_id,recorder_id,event_id,created_at) '
                 "VALUES(?,?,'task',?,'comment',?,?,?,?,?)", project, identity, task, text, self.owner, self.owner, event, AT)
        return {'kind': 'owner_note', 'id': 'task-note:' + identity}

    def thread(self):
        self.sql('INSERT INTO owner_conversations(id,source_key,source_type,source_id,audience,created_at,updated_at) '
                 "VALUES('c','source:global:task:work','task','work','owner_ordubashy',?,?)", AT, AT)
        for identity, author, role, at in (('q', self.owner, 'owner', AT), ('a', self.worker.principal_id, 'coordinator', LATER)):
            self.sql('INSERT INTO owner_conversation_messages(id,conversation_id,created_by,author_role,body,created_at) '
                     "VALUES(?,'c',?,?,'Is it ready?',?)", identity, author, role, at)
        return self.event('owner_conversations', 'c', 'private_message')

    def turn(self, agent, key='ask', redacted=0, indexed=AT):
        turn = projection.Lineage(agent, 'claude', 'one', 'archive').turn_id('native_id', key)
        self.sql('INSERT INTO native_owner_turns(id,agent_id,provider,conversation_id,archive_id,identity_kind,identity_key,'
                 'receipt_id,raw_offset,raw_length,occurred_at,indexed_at,chars,via,redacted) '
                 "VALUES(?,?,'claude','one','archive','native_id',?,'receipt',0,1,?,?,0,'typed',?)", turn, agent, key, AT, indexed, redacted)
        return {'kind': 'owner_chat', 'id': 'chat:' + turn}

    def listed(self, **args):
        return self.ok(self.app.invoke(self.worker, 'inbox_list', {'scope': 'global', **args}))

    def call(self, items=None, *, ctx=None, **args):
        return self.app.invoke(ctx or self.worker, 'inbox_resolve', {'scope': 'global', **({'items': items} if items else {}),
                                                                     **args}, {'idempotency_key': new_id()})

    resolve = fixture.InboxResolveTests.resolve
    intake = fixture.InboxResolveTests.intake
    state = fixture.InboxResolveTests.state
    post, posted, respond, inbox_result, item, event_id, submit, read_submission = (getattr(fixture.InboxResolveTests, name)
        for name in ('post', 'posted', 'respond', 'inbox_result', 'item', 'event_id', 'submit', 'read_submission'))

    def acknowledged(self, event):
        return self.one('SELECT acknowledged_at FROM inbox_deliveries WHERE event_id=?', event)[0]

    # ----- one message by its event --------------------------------------------------------------------------------

    def test_a_task_note_is_listed_read_and_resolved(self):
        event = self.event('tasks', 'work', 'updated')
        source = self.note('n', event)
        row = self.listed()['items'][0]
        self.assertEqual((row['kind'], row['status']), ('owner_note', 'open'))
        detail = self.listed(event_id=row['id'])
        self.assertEqual(detail['next_action'], {'tool': 'inbox_resolve', 'arguments': {'event_id': row['id']}})

        item = self.work(text='Order the parts')
        receipt = self.resolve([item, {'kind': 'result', 'text': 'Call them', 'evidence': {'kind': 'receipt', 'id': 'none'}}],
                               event_id=row['id'])
        self.assertEqual((receipt['event_state'], receipt['remaining'], receipt['missing'][0]['fields']),
                         ('partial', ['c2'], ['evidence']))
        self.assertEqual(receipt['saved'][0]['key'], f"owner_note:{source['id']}:1:track")
        self.assertEqual(self.one('SELECT source_ref FROM task_outcomes')[0], f"owner-note:{source['id']}#clause:c1")
        older = next(row_ for row_ in self.listed(after=event)['items'] if row_['id'] == row['id'])
        self.assertEqual(older['status'], 'partial')
        detail = self.listed(event_id=row['id'])
        self.assertEqual(([ask['clause'] for ask in detail['asks']], detail['missing_evidence'][0]['clause']), (['c2'], 'c2'))
        self.assertEqual(detail['links'][0]['type'], 'task')

        self.assertEqual(self.resolve([item], event_id=row['id'])['saved'], receipt['saved'])
        changed = self.resolve([{**item, 'description': 'Something else'}], event_id=row['id'])
        self.assertEqual((changed['conflicts'][0]['clause'], self.count('task_outcomes')), ('c1', 1))
        done = self.resolve([{'kind': 'result', 'clause': 'c2', 'evidence': {'kind': 'reply', 'id': self.reply()}}],
                            event_id=row['id'], complete=True)
        self.assertEqual((done['event_state'], done['remaining']), ('handled', []))
        self.assertIsNotNone(self.acknowledged(event))
        self.assertNotIn(row['id'], [found['id'] for found in self.listed()['items']])
        self.assertEqual(self.resolve([{'kind': 'information', 'text': 'A missed fact'}, self.work(text='A missed ask',
                                       next_check_at='never')], source=source)['event_state'], 'partial')

    def test_a_private_thread_is_listed_read_and_resolved(self):
        event = self.thread()
        row = self.listed()['items'][0]
        self.assertEqual((row['kind'], row['status']), ('owner_thread', 'open'))
        self.assertEqual(self.listed(event_id=row['id'])['input']['notes'][0]['id'], 'thread:q')
        receipt = self.resolve([{'kind': 'answer', 'text': 'Is it ready', 'reply_id': 'thread:a'}], event_id=row['id'],
                               complete=True)
        self.assertEqual((receipt['event_state'], receipt['saved'][0]['id']), ('handled', 'thread:a'))
        self.assertIsNotNone(self.acknowledged(event))

    def test_an_event_with_several_notes_is_resolved_note_by_note(self):
        event = self.event('tasks', 'work', 'updated')
        sources = [self.note(name, event) for name in ('n1', 'n2')]
        row = self.listed()['items'][0]
        self.assertIn('task-note:n2', self.refused(self.call([NO_ASK], event_id=row['id'], complete=True),
                                                   'validation_error')['message'])
        for source in sources:
            self.assertEqual(self.listed(event_id=row['id'])['next_action']['arguments'], {'source': source})
            self.assertIsNone(self.acknowledged(event))
            self.assertEqual(self.resolve([NO_ASK], source=source, complete=True)['event_state'], 'handled')
        self.assertIsNotNone(self.acknowledged(event))

    def test_a_project_note_is_recorded_in_its_project(self):
        source = self.note('p', self.event('tasks', 'project-work', 'updated', self.project), self.project, 'project-work')
        receipt = self.resolve([self.work(text='New work'), self.work(text='Global work', task_id='work')], source=source,
                               complete=True)
        self.assertEqual((receipt['event_state'], receipt['conflicts']), ('handled', []))
        self.assertEqual(self.one("SELECT project_id FROM tasks WHERE title='New work'")[0], self.project)

    def test_a_note_is_a_notification_for_another_agent(self):
        peer = self.agent('session')
        event = self.event('tasks', 'work', 'updated', to=peer)
        source = self.note('n', event)
        self.refused(self.call([NO_ASK], ctx=peer, event_id=event), 'validation_error')
        self.refused(self.call([NO_ASK], ctx=peer, source=source, complete=True), 'forbidden')
        self.assertEqual(self.resolve(ctx=peer, event_id=event)['event_state'], 'handled')
        self.assertIsNotNone(self.acknowledged(event))
        self.assertEqual(self.count('intake_ledger'), 0)

    # ----- a message to the inbox, as one from Telegram ------------------------------------------------------------

    def message(self, identity='m', sender=None, body='Is the lease sent?'):
        event = self.event('agent_messages', identity, 'direct_message')
        sender = sender or self.owner
        self.sql('INSERT INTO agent_messages(id,event_id,sender_id,recipient_id,thread_id,body,created_at,current_sender_id,'
                 "current_recipient_id) VALUES(?,?,?,?,?,?,?,?,?)", identity, event, sender,
                 self.worker.principal_id, identity, body, AT, sender, self.worker.principal_id)
        return event

    def test_the_owners_inbox_message_is_recorded_like_a_chat_message(self):
        event = self.message()
        [row] = self.listed()['items']
        self.assertEqual((row['kind'], row['status']), ('owner_chat', 'open'))
        self.assertEqual(self.listed(event_id=row['id'])['input']['body'], 'Is the lease sent?')
        answer = {'kind': 'answer', 'text': 'Asked whether the lease is sent', 'pending_reply': True}
        receipt = self.resolve([answer], event_id=row['id'], complete=True)
        self.assertEqual((receipt['event_state'], receipt['pending']), ('partial', [{'clause': 'c1', 'kind': 'answer'}]))
        self.assertIsNone(self.acknowledged(event))
        self.settle((fixture.NEXT, 'answer'))
        self.assertEqual(self.resolve(source={'kind': 'owner_chat', 'id': 'message:m'})['event_state'], 'handled')
        self.assertIsNotNone(self.acknowledged(event))

    def test_a_rule_in_a_note_or_an_inbox_message_is_quoted(self):
        source = self.note('n', self.event('tasks', 'work', 'updated'), text='Always order two spares.')
        receipt = self.resolve([{'kind': 'information', 'text': 'Spares'}], source=source)
        self.assertIn('"Always order two spares."', receipt['lasting_rule'])
        event = self.message(body='[Telegram message m]\nFrom now on send it as one file.')
        receipt = self.resolve([{'kind': 'information', 'text': 'Files'}], event_id=event)
        self.assertIn('"From now on send it as one file."', receipt['lasting_rule'])

    def test_where_the_rule_went_stays_on_an_answer_the_host_fills_in(self):
        source = self.turn(self.worker.principal_id)
        self.resolve([{'kind': 'answer', 'text': 'Asked for the price', 'pending_reply': True, 'rule': {'one_time': True}}],
                     source=source, complete=True)
        self.settle((fixture.NEXT, 'answer'))
        self.assertIn('"rule"', self.one('SELECT dispositions_json FROM intake_ledger')[0])
        self.assertEqual(self.resolve(source=source)['event_state'], 'handled')

    def test_an_agents_message_stays_a_notification_and_the_refusal_names_the_way(self):
        event = self.message(sender=self.agent('session').principal_id)
        self.assertEqual(self.listed()['items'][0]['kind'], 'notification')
        refused = self.refused(self.call([NO_ASK], event_id=event), 'validation_error')
        self.assertIn('source instead of event_id', refused['message'])
        self.assertEqual(self.resolve(event_id=event)['event_state'], 'handled')

    # ----- direct chat ---------------------------------------------------------------------------------------------

    def test_a_chat_answer_waits_for_its_reply(self):
        source = self.turn(self.worker.principal_id)
        closing = self.resolve(source=source)
        self.assertEqual(closing['next_action']['arguments'], {'source': source, 'items': [NO_ASK], 'complete': True})
        self.assertEqual(self.count('intake_ledger'), 0)
        answer = {'kind': 'answer', 'text': 'Asked for the price', 'pending_reply': True}
        for _ in range(2):
            receipt = self.resolve([answer], source=source, complete=True)
            self.assertEqual((receipt['event_state'], receipt['remaining'], receipt['pending'], receipt['missing']),
                             ('partial', ['c1'], [{'clause': 'c1', 'kind': 'answer'}], []))
        done = self.resolve([{'kind': 'answer', 'clause': 'c1', 'reply_id': self.reply()}], source=source)
        self.assertEqual((done['event_state'], 'pending' in done), ('handled', False))

    def settle(self, *ends):
        with self.db.transaction() as uow:
            PendingReplies().settle(uow, self.worker.principal_id, ends)

    def pending(self):
        source = self.turn(self.worker.principal_id)
        self.resolve([{'kind': 'answer', 'text': 'Asked for the price', 'pending_reply': True}], source=source, complete=True)
        return source

    def test_the_host_fills_in_the_reply_and_the_message_is_handled(self):
        source = self.pending()
        self.settle((AT, 'earlier'))
        self.assertEqual(self.resolve(source=source)['event_state'], 'partial')
        self.settle((AT, 'earlier'), (fixture.NEXT, 'answer'), (fixture.NEXT, None))
        receipt = self.resolve(source=source)
        self.assertEqual((receipt['event_state'], receipt['saved'][0]['id']), ('handled', 'reply:answer'))
        self.assertEqual(self.listed()['items'], [])

    def test_a_turn_without_a_reply_reopens_the_answer_with_one_event(self):
        source = self.pending()
        self.settle((fixture.NEXT, None))
        self.settle((fixture.NEXT, None))
        [row] = self.listed()['items']
        self.assertEqual((row['kind'], row['status'], row['event_type']), ('owner_chat', 'needs_attention', 'reply_missing'))
        detail = self.listed(event_id=row['id'])
        self.assertEqual(([(ask['clause'], ask['kind']) for ask in detail['asks']], detail['input']['notes']),
                         ([('c1', 'answer')], [{'id': source['id']}]))
        receipt = self.resolve([{'kind': 'answer', 'clause': 'c1', 'reply_id': self.reply()}], event_id=row['id'])
        self.assertEqual((receipt['event_state'], self.listed()['items']), ('handled', []))

    def test_a_note_reopens_when_what_it_waits_on_ends(self):
        event = self.event('tasks', 'work', 'updated')
        source = self.note('n', event)
        item = self.work('dependency', 'Wait for it', ref={'type': 'task', 'id': 'work'})
        self.assertEqual(self.resolve([item], source=source, complete=True)['event_state'], 'handled')
        for good in (True, False, False):
            with self.db.transaction() as uow:
                reopened = dependency_ended(uow, ref_type='task', ref_id='work', good=good, actor_id=None)
        self.assertEqual(reopened, [])
        [row] = self.listed()['items']
        self.assertEqual((row['kind'], row['status'], row['event_type']), ('owner_note', 'needs_attention', 'dependency_ended'))
        receipt = self.resolve([{'kind': 'result', 'clause': 'c1', 'evidence': {'kind': 'reply', 'id': self.reply()}}],
                               event_id=row['id'])
        self.assertEqual((receipt['event_state'], self.listed()['items']), ('handled', []))

    def test_another_agents_chat_is_recorded_without_a_pending_reply(self):
        source = self.turn(self.agent('session').principal_id)
        receipt = self.resolve([{'kind': 'answer', 'text': 'Asked for the price', 'pending_reply': True},
                                self.work(text='Find the price')], source=source)
        self.assertEqual((receipt['missing'], len(receipt['saved'])),
                         ([{'clause': 'c1', 'kind': 'answer', 'fields': ['reply_id']}], 1))

    def test_a_redacted_and_an_unknown_message_answer_alike(self):
        redacted = self.turn(self.worker.principal_id, redacted=1)
        errors = [self.refused(self.call([NO_ASK], source=source), 'not_found')['message'] for source in (
            redacted, {'kind': 'owner_chat', 'id': 'chat:none'}, {'kind': 'owner_note', 'id': redacted['id']})]
        self.assertEqual(len(set(errors)), 1)
        self.refused(self.call([NO_ASK], source=redacted, expected_version=1), 'validation_error')

    def test_the_receipt_of_the_tasks_worker_proves_a_result(self):
        peer, source = self.agent('session'), self.turn(self.worker.principal_id)
        written = self.app.invoke(peer, 'tasks_update', {'scope': 'global', 'task_id': 'work', 'changes': {'title': 'Sent it'}},
                                  {'idempotency_key': new_id()})
        self.ok(written)
        result = {'kind': 'result', 'text': 'Send it', 'evidence': {'kind': 'receipt', 'id': written.receipt_id}}
        self.assertEqual(self.resolve([result], source=source)['missing'][0]['fields'], ['evidence'])
        self.sql("UPDATE tasks SET worker_ids_json=json_array(?) WHERE id='work'", peer.principal_id)
        self.resolve([self.work(text='Watch it', task_id='work')], source=source)
        receipt = self.resolve([{**result, 'clause': 'c1'}], source=source, complete=True)
        self.assertEqual((receipt['event_state'], receipt['saved'][0]['id']), ('handled', written.receipt_id))

    # ----- how the owner was told ----------------------------------------------------------------------------------

    def status(self):
        return self.listed()['status']

    def test_a_result_stays_untold_until_a_reply_written_after_it_is_named(self):
        source, early = self.turn(self.worker.principal_id), self.reply('On it.')
        self.resolve([self.work(text='Watch it', task_id='work')], source=source)
        written = self.app.invoke(self.worker, 'tasks_update', {'scope': 'global', 'task_id': 'work',
                                  'changes': {'title': 'Sent it'}}, {'idempotency_key': new_id()})
        result = {'kind': 'result', 'text': 'Send it', 'evidence': {'kind': 'receipt', 'id': written.receipt_id}}
        receipt = self.resolve([result], source=source, complete=True)
        self.assertEqual((receipt['event_state'], receipt['untold'].split(':')[0]), ('handled', 'c2'))
        self.assertEqual((self.status()['untold'], self.status()['untold_oldest']),
                         (1, [{'kind': 'owner_chat', 'id': source['id'], 'clause': 'c2', 'title': 'Send it'}]))

        told = {'kind': 'result', 'clause': 'c2'}
        self.assertIn('before', self.resolve([{**told, 'reply_id': early}], source=source)['untold'])
        self.ok(self.app.invoke(self.worker, 'tasks_comment', {'scope': 'global', 'task_id': 'work', 'text': 'For the team.'},
                                {'idempotency_key': new_id()}))
        unseen = self.one('SELECT id FROM thread_messages ORDER BY rowid DESC LIMIT 1')[0]
        self.assertIn('no reply the owner can see', self.resolve([{**told, 'reply_id': unseen}], source=source)['untold'])
        self.assertNotIn('untold', self.resolve([{**told, 'reply_id': self.reply()}], source=source))
        self.assertEqual((self.status()['untold'], 'untold_oldest' in self.status()), (0, False))
        # A repeat of what is stored changes nothing, and nothing to tell needs no reply.
        self.assertNotIn('untold', self.resolve([result | {'clause': 'c2'}], source=source))
        quiet = self.resolve([{**result, 'text': 'Send it again', 'not_needed': True}], source=source)
        self.assertNotIn('untold', quiet)

    def test_one_reply_covers_different_messages_only_when_they_are_named_together(self):
        answer = {'kind': 'answer', 'text': 'Asked for the price', 'pending_reply': True}
        first, second = (self.turn(self.worker.principal_id, key) for key in ('first', 'second'))
        self.assertNotIn('also_pending', self.resolve([answer], source=first, complete=True))
        self.assertIn(first['id'], self.resolve([answer], source=second, complete=True)['also_pending'])
        self.settle((fixture.NEXT, 'answer'))
        self.assertEqual([row['event_type'] for row in self.listed()['items']], ['reply_unnamed'] * 2)

        third, fourth = (self.turn(self.worker.principal_id, key) for key in ('third', 'fourth'))
        self.resolve([answer], source=third, complete=True)
        named = self.resolve([answer | {'same_reply': [third['id']]}], source=fourth, complete=True)
        self.assertNotIn('also_pending', named)
        self.settle((fixture.NEXT, 'both'))
        for source in (third, fourth):
            self.assertEqual(self.resolve(source=source)['saved'][0]['id'], 'reply:both')

    def test_a_pending_telling_of_a_card_answer_is_settled_by_the_turn(self):
        self.intake()
        blocker = self.work('blocker', 'Order them', pending_reply=True)
        receipt = self.resolve([blocker], event_id=self.event, expected_version=self.version, complete=True)
        self.assertEqual((receipt['event_state'], 'untold' in receipt), ('handled', False))
        self.settle((fixture.NEXT, None))
        self.assertEqual((self.status()['untold'], self.state()['dispositions'][0]['told']), (1, None))

        name = self.status()['untold_oldest'][0]
        again = {'kind': 'blocker', 'clause': name['clause'], 'pending_reply': True}
        self.resolve([again], source={'kind': name['kind'], 'id': name['id']})
        self.assertEqual(self.status()['untold'], 0)
        # The card named by its event, together with a chat answer of the same turn.
        answer = {'kind': 'answer', 'text': 'Asked for the price', 'pending_reply': True, 'same_reply': [self.event]}
        receipt = self.resolve([answer], source=self.turn(self.worker.principal_id), complete=True)
        self.assertNotIn('also_pending', receipt)
        self.settle((fixture.NEXT, 'answer'))
        self.assertEqual(self.state()['dispositions'][0]['told'], {'reply_id': 'reply:answer'})
        self.assertEqual(self.status()['untold'], 0)

    def test_owner_work_that_nothing_will_bring_up_is_counted_as_idle(self):
        source = self.turn(self.worker.principal_id)
        self.resolve([self.work(text='Order the parts')], source=source, complete=True)
        self.assertEqual(self.status()['idle_work'], 0)
        self.sql("UPDATE task_outcomes SET next_check_at='2026-12-01T00:00:00Z'")
        found = self.status()
        self.assertEqual((found['idle_work'], [item['title'] for item in found['idle_work_oldest']]),
                         (1, ['Order the parts']))
        # Waiting for the owner is no idle work.
        self.sql('UPDATE task_outcomes SET next_actor_id=?', self.owner)
        self.assertEqual(self.status()['idle_work'], 0)


if __name__ == '__main__':
    unittest.main()
