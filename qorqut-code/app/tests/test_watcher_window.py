"""``watcher_window_read``: what the Watcher's timeline holds, that a long window is served once each over its pages, and
the receipt its report asks for. The Trace file is the synthetic fixture of ``test_trace_read``."""
import json
import tempfile
import unittest
from uuid import NAMESPACE_URL, uuid4, uuid5

from qorqut_operations.contracts import InvocationOptions, new_id, plain

from qorqut.native_chat import store as chat
from qorqut.native_chat.contracts import InputRequest
from qorqut.trace import read
from qorqut.trace.tools import Trace
from qorqut.watcher.operations import Watcher
from qorqut.watcher.window import Window

import test_trace_read as fixtures
from test_experience import ExperienceCase
from test_trace_read import T

NOT_READ = 'You have not read your window to its end'


class WindowCase(ExperienceCase):
    """The Watcher's tools on the private-thread test runtime, over a synthetic Trace, with one running run."""

    def setUp(self):
        super().setUp()
        self.watcher = self.agent('watcher', 'Watcher')
        contexts = {ctx.principal_id: ctx for ctx in (self.runtime.owner, self.runtime.coordinator, self.runtime.worker,
                                                      self.applier, self.watcher)}
        self.runtime.application.policy.context_for = lambda agent, **_: contexts[agent]
        with self.runtime.database.transaction() as uow:
            for identity, name in ((self.lead, 'Ordubashy'), (self.worker, 'Atlas')):
                uow.connection.execute('UPDATE principals SET display_name=? WHERE id=?', (name, identity))
        self.ids = {'lead': self.lead, 'worker': self.worker}
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = fixtures.Fixture(directory.name)
        self.addCleanup(self.store.connection.close)
        trace = Trace(self.runtime, root=self.store.root, zone='UTC', body=lambda root, source: self.store.bodies.get(source))
        Watcher(self.runtime, window=Window(self.runtime, trace=trace)).register()
        self.run_id = self.run_row()

    # ----- fixtures --------------------------------------------------------------------------------------------------

    def run_row(self, slot=T(8)):
        identity = new_id()
        with self.runtime.database.transaction() as uow:
            uow.repository('watcher_runs').insert({
                'id': identity, 'state': 'running', 'slot': slot, 'window_start': T(0), 'window_end': slot,
                'agent_id': self.watcher.principal_id, 'conversation_id': None, 'attempts': 1, 'queued_at': slot,
                'started_at': slot, 'seen_at': None, 'finished_at': None, 'result_json': None})
        return identity

    def session(self, name, client='claude'):
        """An agent that is a session Ordubashy manages, named ``name.lower()`` in ``event`` and ``said``."""
        identity = self.ids[name.lower()] = self.agent(f'session-{name.lower()}', name).principal_id
        with self.runtime.database.transaction() as uow:
            uow.connection.execute(
                'INSERT INTO sessions(id,type,title,manager_id,state,task_ids_json,arguments_json,toolkits_json,client,model,'
                "folder,created_at) VALUES(?,'general',?,?,'running','[]','{}','[]',?,'sonnet','/session',?)",
                (identity, name, self.lead, client, T(0)))

    def sent(self, agent, text):
        """The input that delivers a message of Ordubashy's to a session."""
        agent = self.ids[agent]
        request = InputRequest(agent, 'direct_message', new_id(), text, principal_id=self.lead)
        with self.runtime.database.transaction() as uow:
            binding = {'agent_id': agent, 'provider': 'claude', 'conversation_id': 's1', 'id': 'binding'}
            uow.connection.execute(
                'INSERT INTO native_sessions(id,agent_id,provider,conversation_id,generation,transport,process_pid,'
                'process_started,observed_at,verified_at) VALUES(?,?,?,?,?,?,?,?,?,?)',
                ('binding', agent, 'claude', 's1', 1, 'terminal', 1, 'started', T(0), T(0)))
            return chat.insert_input(uow.connection, binding, request, chat.request_hash(request), state='submitting')['id']

    def event(self, ts, kind, summary, agent='lead', **more):
        return self.store.add(ts, kind, summary, agent=self.ids[agent], **more)

    def said(self, ts, text, agent='lead', **more):
        """An owner message to an agent."""
        return self.event(ts, 'owner_message', ' '.join(text.split())[:80], agent, actor='owner',
                          target=f'agent:{self.ids[agent]}', body=text, **more)

    def call_of(self, ts, tool, summary, agent='lead', body=None, status='ok'):
        return self.event(ts, 'tool_call', summary, agent, body=body,
                          refs={'tool': tool, 'server': 'qorqut', 'status': status})

    def batch(self, ts, calls, statuses, status='ok'):
        """One ``operations_batch`` call: ``calls`` are ``(id, operation, arguments)``."""
        body = {'input': {'operations': [{'id': key, 'operation': name, 'arguments': arguments}
                                         for key, name, arguments in calls]},
                'result': json.dumps({'operation_statuses': [{'id': key, 'status': found} for key, found in statuses]})}
        return self.call_of(ts, 'operations_batch', 'operations_batch of several calls', body=body, status=status)

    def message(self, sender, recipient, body, created_at):
        identity = new_id()
        with self.runtime.database.transaction() as uow:
            event = uow.connection.execute(
                'INSERT INTO inbox_events(project_id,source_type,source_id,actor_id,event_type,summary,created_at) '
                "VALUES(NULL,'agent_messages',?,?,'direct_message',?,?)", (identity, sender, body[:50], created_at)).lastrowid
            uow.connection.execute(
                'INSERT INTO agent_messages(id,event_id,project_id,sender_id,recipient_id,reply_to,thread_id,body,created_at,'
                'current_sender_id,current_recipient_id) VALUES(?,?,NULL,?,?,NULL,?,?,?,?,?)',
                (identity, event, sender, recipient, identity, body, created_at, sender, recipient))
        return identity

    def window(self, cursor=None):
        return self.ok('watcher_window_read', {} if cursor is None else {'cursor': cursor}, ctx=self.watcher)

    def pages(self):
        found = [self.window()]
        while 'next_cursor' in found[-1]:
            found.append(self.window(found[-1]['next_cursor']))
            self.assertLess(len(found), 50, 'the pages did not end')
        return found

    def report(self, **more):
        return self.runtime.application.invoke(self.watcher, 'watcher_report_send',
                                               {'scope': 'global', 'summary': 'One watch.', **more},
                                               InvocationOptions(idempotency_key=new_id()))

    def assert_not_reported(self, result):
        self.assertEqual((result.status, result.error and result.error['code']), ('error', 'validation_error'))
        self.assertIn(NOT_READ, result.error['message'])
        with self.runtime.database.read() as uow:
            self.assertEqual(uow.connection.execute("SELECT count(*) FROM watcher_runs WHERE state='done'").fetchone()[0], 0)
            self.assertEqual(uow.connection.execute('SELECT count(*) FROM watcher_items').fetchone()[0], 0)

    # ----- the pages and the receipt ---------------------------------------------------------------------------------

    def test_a_long_window_is_served_once_each_over_several_pages_and_only_then_reported(self):
        marks, filler = [], 'The ledger for the autumn needs a second look. ' * 3

        def marked():
            marks.append(f'<{len(marks)}>')
            return marks[-1]

        for number in range(100):
            minute = number * 4
            hour, minute = minute // 60, minute % 60
            self.said(T(hour, minute), f'{marked()} {filler}')
            for reply in range(3):
                text = f'{marked()} {filler}'
                self.event(T(hour, minute, 10 + reply), 'assistant_text', text, body=text)
            if number % 5 == 0:        # entries of the other two shapes, so page breaks fall among them too
                calls = [(key, 'tasks_create', {'title': f'{marked()} {filler}'}) for key in ('a', 'b', 'c')]
                self.batch(T(hour, minute, 20), calls, [(key, 'succeeded') for key, _, _ in calls])
                self.message(self.worker, self.lead, f'{marked()} {filler}', T(hour, minute, 30))

        first = self.window()
        self.assertIn('next_cursor', first)
        self.assertNotIn('window_receipt', first)
        self.assert_not_reported(self.report(items=[{'kind': 'stalled_work', 'text': 'Quiet.', 'evidence': 'task:abc',
                                                     'record': 'abc'}]))

        pages = self.pages()
        self.assertGreater(len(pages), 3)
        self.assertEqual([('next_cursor' in page, 'window_receipt' in page) for page in pages],
                         [(True, False)] * (len(pages) - 1) + [(False, True)])
        for page in pages:
            self.assertLessEqual(read.cost(page['report']), read.PAGE_CHARACTERS - read.PAGE_RESERVE)
        shown = '\n'.join(page['report'] for page in pages)
        self.assertEqual([mark for mark in marks if shown.count(mark) != 1], [])
        self.assertEqual(sum(page['entries'] for page in pages), len(marks))
        positions = [shown.index(mark) for mark in marks[:4]]
        self.assertEqual(positions, sorted(positions), 'oldest first')

        reported = self.report(window_receipt=pages[-1]['window_receipt'])
        self.assertEqual(reported.status, 'ok', reported.error and plain(reported.error))

    def test_a_cursor_or_a_receipt_of_another_run_is_refused_and_no_other_role_reads(self):
        for number in range(40):
            self.said(T(1, number), f'Request {number}. ' + 'x' * 1500)
        pages = self.pages()
        cursor, receipt = pages[0]['next_cursor'], pages[-1]['window_receipt']
        with self.runtime.database.transaction() as uow:
            uow.repository('watcher_runs').update(self.run_id, {'state': 'abandoned'})
        self.run_row(slot=T(12))
        for given in (cursor, 'not-a-cursor', ''):
            self.refused('watcher_window_read', {'cursor': given}, ctx=self.watcher,
                         says='Call watcher_window_read without a cursor to start again')
        self.assert_not_reported(self.report(window_receipt=receipt))
        for ctx in (self.runtime.owner, self.runtime.coordinator, self.runtime.worker, self.applier):
            result = self.call('watcher_window_read', ctx=ctx)
            self.assertEqual(result.status, 'error')
            self.assertIn(result.error['code'], ('forbidden', 'policy_denied'))

    def test_an_empty_window_returns_the_receipt_at_once(self):
        page = self.window()
        self.assertEqual((page['entries'], 'next_cursor' in page), (0, False))
        self.assertEqual(self.report(window_receipt=page['window_receipt']).status, 'ok')

    # ----- what the timeline holds -----------------------------------------------------------------------------------

    def test_the_timeline_holds_what_belongs_each_cut_to_its_length(self):
        lead = f'agent:{self.lead}'
        long_words = self.said(T(1, 0), 'Please send the invoice. ' + 'a' * 2500)
        self.said(T(1, 1), 'Atlas, check the totals. ' + 'b' * 400, 'worker')
        self.event(T(1, 2), 'telegram_in', 'Call the bank', actor='owner', target=lead, body='Call the bank on Friday.',
                   refs={'telegram_message_id': 7})
        self.said(T(1, 2, 3), 'Call the bank on Friday.', refs={'telegram_message_id': '7'})
        self.event(T(1, 3), 'signoff_answered', "approved Ordubashy's card: Buy the domain", actor='owner', target=lead,
                   source='db:signoffs#card', refs={'decision_kind': 'approve', 'signoff_title': 'Buy the domain'},
                   body="approved Ordubashy's card: Buy the domain\nThe price is low.\n\n— approved —\nYes, buy it today.")
        self.event(T(1, 4), 'signoff_raised', 'Signoff raised: Pay the rent', refs={'signoff_title': 'Pay the rent'})
        self.event(T(1, 5), 'signoff_outcome', "applied Ordubashy's card: Buy the domain (succeeded)", actor='system',
                   target=lead)
        self.event(T(1, 6), 'owner_interrupt', 'stopped the turn', actor='owner', target=lead)
        self.call_of(T(1, 7), 'tasks_create', 'tasks_create "Renew the lease"')
        self.call_of(T(1, 8), 'tasks_list', 'tasks_list UNSHOWN-read')
        self.call_of(T(1, 9), 'inbox_acknowledge', 'inbox_acknowledge UNSHOWN-inbox')
        self.call_of(T(1, 9, 10), 'context_instruct', 'context_instruct "Keep the ferry times"')
        self.call_of(T(1, 9, 20), 'context_find', 'context_find UNSHOWN-context-read')
        self.call_of(T(1, 9, 30), 'signoffs_reject', 'signoffs_reject UNSHOWN-dropped-card')
        self.event(T(1, 10), 'thinking', 'UNSHOWN-thinking')
        self.event(T(1, 11), 'nudge', 'UNSHOWN-nudge', actor='system', target=lead)
        self.event(T(1, 12), 'assistant_text', 'UNSHOWN-worker-reply', 'worker')
        self.call_of(T(1, 13), 'tasks_create', 'tasks_create UNSHOWN-worker-call', 'worker')
        self.said(T(9, 0), 'UNSHOWN-after-the-window')
        # A Telegram reply on a card, saved as a note, is recorded three ways.
        note = 'Ask for a vegetarian menu too. ' + 'd' * 2500
        card = {'signoff_title': 'Pick a caterer'}
        self.event(T(1, 13, 30), 'telegram_in', note[:60], actor='owner', target=lead, body=note,
                   refs={'telegram_message_id': 'row-8', 'signoff_note_id': 'n1'})
        self.event(T(1, 13, 31), 'signoff_note', "note on Ordubashy's card: Pick a caterer", actor='owner', target=lead,
                   source='db:signoff_notes#n1', refs={'note_id': 'n1', **card},
                   body=f"note on Ordubashy's card: Pick a caterer\n{note}")
        self.said(T(1, 13, 32), note, refs={'signoff_note_id': 'n1', **card})
        self.event(T(1, 13, 40), 'signoff_note', 'UNSHOWN-note-on-another-card', 'worker', actor='owner',
                   refs={'note_id': 'n2'})
        self.batch(T(1, 14), [
            ('a', 'tasks_create', {'title': 'Draft the letter'}), ('b', 'tasks_update', {'title': 'Close the books'}),
            ('c', 'tasks_create', {'title': 'UNSHOWN-not-run'}),
            ('d', 'signoffs_input_create', {'form': {'title': 'Choose the venue'}}),
            ('e', 'agents_message_send', {'message': 'UNSHOWN-batch-message'}),
            ('f', 'tasks_list', {'title': 'UNSHOWN-batch-read'})],
            [('a', 'succeeded'), ('b', 'failed'), ('c', 'not_run'), ('d', 'succeeded'), ('e', 'succeeded'),
             ('f', 'succeeded')], status='error')
        self.call_of(T(1, 15), 'operations_batch', 'operations_batch with no body left')
        sent = self.message(self.lead, self.worker, 'Please total the columns. ' + 'c' * 600, T(2, 0))
        self.message(self.worker, self.lead, 'The totals are done.', T(2, 1))
        self.message(self.watcher.principal_id, self.lead, 'UNSHOWN-watcher', T(2, 2))
        self.message(self.owner, self.lead, 'UNSHOWN-human', T(2, 3))
        self.message(self.worker, self.lead, 'UNSHOWN-old', T(9, 1))

        # A session: its manager's brief and follow-up are recorded as the owner's; what the owner typed to it stays, also
        # when it opens a conversation.
        self.session('Scout')
        self.said(T(3, 0), 'UNSHOWN-brief: count the chairs.', 'scout', conversation='s1',
                  refs={'record_uuid': str(uuid5(NAMESPACE_URL, 'brief'))})
        self.said(T(3, 1), 'Count the tables too.', 'scout', conversation='s1', refs={'record_uuid': str(uuid4())})
        self.said(T(3, 2), 'Message from your manager:\n\nUNSHOWN-follow-up', 'scout', conversation='s1',
                  refs={'record_uuid': str(uuid4()), 'native_input_id': self.sent('scout', 'UNSHOWN-follow-up')})
        self.said(T(3, 3), 'And the lamps.', 'scout', conversation='s2', refs={'record_uuid': str(uuid4())})

        # Codex keeps no uuid of ours: there the first message and one that says so are the manager's.
        self.session('Ranger', 'codex')
        for minute, text in enumerate(('UNSHOWN-codex-brief', 'Message from your manager: UNSHOWN-codex-follow-up', 'Count the doors.')):
            self.said(T(3, 4, minute), text, 'ranger', conversation='c1', refs={'record_uuid': str(uuid4())})

        report = self.window()['report']
        self.assertNotIn('UNSHOWN', report)
        self.assertIn('Count the doors.', report)
        lines = report.split('\n')

        def line(words):
            found, = [line for line in lines if words in line]
            return found

        words = line('Please send the invoice.')
        self.assertTrue(words.endswith(f'a… (trace_open {long_words})'), words[-80:])
        self.assertIn('owner → Ordubashy  owner_message', words)
        self.assertEqual(words.split(']  ')[1].index('…'), 2000)
        other = line('Atlas, check the totals.')
        self.assertIn('owner → Atlas', other)
        self.assertEqual(other.split(']  ')[1].index('…'), 300)
        self.assertIn('owner → Scout', line('Count the tables too.'))
        self.assertIn('owner → Scout', line('And the lamps.'))
        self.assertIn('telegram_in', line('Call the bank on Friday.'))
        self.assertIn('"Buy the domain": Yes, buy it today.', report)
        self.assertNotIn('The price is low.', report)
        noted = line('Ask for a vegetarian menu too.')
        self.assertIn('signoff_note', noted)
        self.assertEqual(noted.split(']  ')[1].index('…'), 2000)
        self.assertTrue(noted.split(']  ')[1].startswith('"Pick a caterer": Ask for'))
        self.assertIn('signoff_raised', line('Pay the rent'))
        self.assertIn('signoff_outcome', line('(succeeded)'))
        self.assertIn('owner_interrupt', line('stopped the turn'))
        self.assertIn('tool_call', line('Renew the lease'))
        self.assertIn('tool_call', line('Keep the ferry times'))
        self.assertNotIn('→ succeeded', line('Draft the letter'))
        self.assertIn('tasks_update → failed "Close the books"', report)
        self.assertIn('signoff_raised', line('Choose the venue'))
        line('operations_batch with no body left')
        message = line('Please total the columns.')
        self.assertIn('Ordubashy → Atlas  agent_message', message)
        self.assertTrue(message.endswith('c… (agents_messages_list)'))
        self.assertNotIn(sent, report, 'the public id, not the internal one')
        self.assertIn('Atlas → Ordubashy', line('The totals are done.'))


if __name__ == '__main__':
    unittest.main()
