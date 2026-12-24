"""A read-and-acknowledge request: posted by the coordinator, acknowledged by the owner, never a decision or a blocker."""
from dataclasses import replace
from pathlib import Path
import tempfile
import unittest

import no_real_clients  # noqa: F401 - before every product import
from qorqut_operations.contracts import DomainError, Principal, new_id, plain

import private_thread_runtime as chats
import test_signoff_sources as fixture
from qorqut.attention_queue import queue

REPORT = {'title': 'Daily report, 12 Nov', 'kind': 'acknowledge', 'selection_mode': 'none',
          'explanation': '## Forgotten\n\nNothing.\n\n## Done\n\n- Linden contract sent ([contract](/files/view?path=linden.pdf))'}
MORNING = '2026-11-12T15:00:00.000000Z'    # 10:00 in New York, after the daily summary hour
NEXT_DAY = '2026-11-13T15:00:00.000000Z'


class AcknowledgeTests(unittest.TestCase):
    setUp = fixture.SignoffSourceTests.setUp
    invoke = fixture.SignoffSourceTests.invoke
    task = fixture.SignoffSourceTests.task

    def agent(self, role):
        identity = new_id()
        profile = {'status': 'active', 'role': {'id': role},
                   'scope': {'kind': 'ecosystem', 'global_capabilities': ['read_global_context']}}
        with self.db.transaction() as uow:
            uow.repository('principals').insert({'id': identity, 'kind': 'agent', 'display_name': role})
            uow.repository('agent_profiles', project_id=None).insert({'agent_id': identity, 'principal_id': identity,
                'name': role, 'workspace': role, 'profile_json': profile})
        return replace(self.ctx, principal=Principal(identity, 'agent'), source='mcp', profile_revision=1)

    def coordinator(self):
        ctx = self.agent('ordubashy')
        self.policy.context_for = lambda principal_id, project_id=None, review_project_id=None, **_: replace(
            ctx if principal_id == ctx.principal_id else self.ctx, project_id=project_id, review_project_id=review_project_id)
        return ctx

    def post(self, ctx, key='daily-report', form=None, **extra):
        return self.app.invoke(ctx, 'signoffs_input_create', {'scope': 'global', 'request_key': key,
            'form': {**REPORT, **(form or {})}, **({'report_task': {'id': 'work', 'project_id': None}} if {**REPORT, **(form or {})}['kind'] == 'acknowledge' else {}), **extra}, {'idempotency_key': new_id()})

    def posted(self, ctx, **arguments):
        result = self.post(ctx, **arguments)
        self.assertEqual(result.status, 'ok', result.error)
        return plain(result.data)['signoff']

    def refused(self, result, code):
        self.assertEqual(result.status, 'error')
        self.assertEqual(result.error['code'], code, result.error)

    def respond(self, signoff, **response):
        return self.signoffs.respond(self.ctx, signoff['id'], proposal_revision=signoff['proposal_revision'],
            payload_hash=signoff['payload_hash'], expected_status_revision=signoff['status_revision'],
            idempotency_key=new_id(), **response)

    def state(self, identity):
        with self.db.read() as uow:
            return uow.repository('signoffs', project_id=None).get(identity)['state']

    def test_only_the_coordinator_posts_one(self):
        signoff = self.posted(self.coordinator())
        self.assertEqual((signoff['category'], signoff['input_kind'], signoff['state']), ('input_request', 'acknowledge', 'pending'))
        # The dashboard tells a daily report from other reports by its request key.
        self.assertEqual(signoff['request_key'], 'daily-report')
        # It is the owner's alone and announces itself without being asked to.
        self.assertEqual(signoff['input']['response_policy'], 'owner_only')
        self.assertEqual((signoff['attention']['notify'], signoff['attention']['urgent'], signoff['attention']['blocking']), (1, 0, 0))
        self.refused(self.post(self.agent('global-worker')), 'forbidden')
        self.refused(self.post(self.ctx), 'forbidden')

    def test_it_asks_nothing_and_blocks_nothing(self):
        ctx = self.coordinator()
        choices = [{'id': 'a', 'label': 'Yes'}, {'id': 'b', 'label': 'No'}]
        self.refused(self.post(ctx, form={'selection_mode': 'single', 'choices': choices}), 'validation_error')
        self.refused(self.post(ctx, form={'notes_required': True}), 'validation_error')
        self.refused(self.post(ctx, source=self.source), 'validation_error')
        for flag in ('urgent', 'blocking'):
            self.refused(self.post(ctx, attention={flag: True, 'reason': 'Read it now'}), 'validation_error')
        signoff = self.posted(ctx)
        linked = self.app.invoke(ctx, 'signoffs_source_link', {'scope': 'global', 'source': self.source,
            'signoff_id': signoff['id']}, {'idempotency_key': new_id()})
        self.refused(linked, 'validation_error')
        raised = self.app.invoke(ctx, 'signoffs_attention_set', {'scope': 'global', 'signoff_id': signoff['id'],
            'attention': {'notify': True, 'urgent': True, 'reason': 'Read it now'}}, {'idempotency_key': new_id()})
        self.refused(raised, 'validation_error')
        self.assertEqual(self.task()['status'], 'working')
        self.assertFalse(self.task()['input_needed'])

    def test_the_owner_acknowledges_without_an_answer(self):
        ctx = self.coordinator()
        signoff = self.posted(ctx)
        self.refused(self.respond(signoff, talk_first=True), 'validation_error')
        self.refused(self.respond(signoff, selected_choices=['x']), 'validation_error')
        self.assertEqual(self.state(signoff['id']), 'pending')
        result = self.respond(signoff)
        self.assertEqual(result.status, 'ok', result.error)
        acknowledged = plain(result.data)['signoff']
        self.assertEqual((acknowledged['state'], acknowledged['decision_state'], acknowledged['actionable']),
                         ('answered', 'acknowledged', False))
        self.assertEqual(acknowledged['decision']['by'], self.owner)
        self.assertIsNone(acknowledged['decision']['message_id'])
        with self.db.read() as uow:
            delivered = uow.connection.execute('SELECT e.event_type FROM inbox_deliveries d JOIN inbox_events e ON e.id=d.event_id '
                "WHERE d.agent_id=? AND e.source_type='signoffs' AND e.source_id=?", (ctx.principal_id, signoff['id'])).fetchall()
        self.assertEqual(sum('response_submitted' in row[0] for row in delivered), 1)

    def test_the_owner_may_acknowledge_with_a_comment(self):
        ctx = self.coordinator()
        signoff = self.posted(ctx)
        result = self.respond(signoff, notes='Looks fine; chase Godel tomorrow.')
        self.assertEqual(result.status, 'ok', result.error)
        acknowledged = plain(result.data)['signoff']
        self.assertEqual(acknowledged['decision_state'], 'acknowledged')
        self.assertIsNotNone(acknowledged['decision']['message_id'])
        with self.db.read() as uow:
            delivered = uow.connection.execute('SELECT e.event_type FROM inbox_deliveries d JOIN inbox_events e ON e.id=d.event_id '
                "WHERE d.agent_id=? AND e.source_type='signoffs' AND e.source_id=?", (ctx.principal_id, signoff['id'])).fetchall()
        self.assertEqual(sum('response_submitted' in row[0] for row in delivered), 1)

    # --- Clearing an acknowledgement that carries an owner comment -------------------------------------------------------

    def events(self, ctx, signoff):
        with self.db.read() as uow:
            return [row['event_id'] for row in uow.connection.execute('SELECT d.event_id FROM inbox_deliveries d JOIN inbox_events e '
                "ON e.id=d.event_id WHERE d.agent_id=? AND e.source_type='signoffs' AND e.source_id=? AND d.acknowledged_at IS NULL "
                'ORDER BY d.event_id', (ctx.principal_id, signoff['id']))]

    @property
    def inbox(self):
        if getattr(self, '_inbox', None) is None:
            from qorqut.inbox.service import InboxService
            # Not registered (the registry is frozen): `clear` runs its apply directly. Who may see an event is the host's rule
            # and has its own tests; here the recipient owns every event.
            self._inbox = InboxService(self.app, None)
            self._inbox.event_visible = lambda ctx, row, uow: True
        return self._inbox

    def clear(self, ctx, ids, refs=None):
        """The acknowledgement operation's own validation and write, in one unit of work like a real call."""
        from types import SimpleNamespace as NS
        from qorqut_operations.contracts import OperationResult
        args = {'scope': 'global', 'consumer_id': ctx.principal_id, 'event_ids': ids, **({'note_refs': refs} if refs is not None else {})}
        try:
            with self.db.transaction() as uow:
                result = self.inbox.apply(ctx, NS(operation_name='inbox_acknowledge', arguments=args), uow)
        except DomainError as error:
            return OperationResult.failure(error)
        return OperationResult.ok(result)

    def pending(self, ctx):
        with self.db.read() as uow:
            return {row['event_id'] for row in uow.connection.execute(
                'SELECT event_id FROM inbox_deliveries WHERE agent_id=? AND acknowledged_at IS NULL', (ctx.principal_id,))}

    def answered(self, ctx, key, notes=None):
        signoff = self.posted(ctx, key=key, form={'title': 'Report ' + key})
        result = self.respond(signoff, **({'notes': notes} if notes else {}))
        self.assertEqual(result.status, 'ok', result.error)
        done = plain(result.data)['signoff']
        return done, self.events(ctx, done)[0], done['decision']['message_id']

    def test_a_commented_acknowledgement_cannot_be_cleared_by_status_alone(self):
        ctx = self.coordinator()
        signoff, event, note = self.answered(ctx, 'plan', 'Whom do we contact? Which ticket is which?')
        self.assertIsNotNone(note)
        with self.db.read() as uow:
            listed = self.inbox.pending(ctx, uow)['items']
        item = next(row for row in listed if row['id'] == event)
        self.assertTrue(item['has_owner_note'])
        # The comment's words come with the event; clearing it still needs the reference read from the Signoff.
        self.assertEqual([entry['text'] for entry in item['entries']], ['Whom do we contact? Which ticket is which?'])
        failure = self.clear(ctx, [event])
        self.refused(failure, 'owner_note_unread')
        self.assertIn(str(event), failure.error['message'])
        self.assertIn('signoffs_get', failure.error['message'])
        self.assertNotIn('Whom do we contact', failure.error['message'])
        self.refused(self.clear(ctx, [event], [{'event_id': event, 'message_id': new_id()}]), 'owner_note_unread')
        self.assertEqual(self.pending(ctx), {event})
        self.assertEqual(self.clear(ctx, [event], [{'event_id': event, 'message_id': note}]).status, 'ok')
        self.assertEqual(self.pending(ctx), {event})  # Receipt is not disposition of the two questions.
        # Retrying a received acknowledgement is harmless and needs no reference.
        self.assertEqual(self.clear(ctx, [event]).status, 'ok')

    def test_a_blank_acknowledgement_clears_by_id(self):
        ctx = self.coordinator()
        signoff, event, note = self.answered(ctx, 'blank')
        self.assertIsNone(note)
        self.assertNotIn('has_owner_note', next(row for row in self.listed(ctx) if row['id'] == event))
        self.assertEqual(self.clear(ctx, [event]).status, 'ok')
        self.assertEqual(self.pending(ctx), set())

    def listed(self, ctx):
        with self.db.read() as uow:
            return self.inbox.pending(ctx, uow)['items']

    def test_a_mixed_batch_is_refused_whole_and_each_reference_clears_only_its_card(self):
        ctx = self.coordinator()
        _, blank, none = self.answered(ctx, 'one')
        _, first, first_note = self.answered(ctx, 'two', 'A question for the second report?')
        _, second, second_note = self.answered(ctx, 'three', 'Another question?')
        for order in ([blank, first], [first, blank]):
            self.refused(self.clear(ctx, order, [{'event_id': blank}]), 'owner_note_unread')
        # One card's note cannot clear another card's event.
        self.refused(self.clear(ctx, [first, second], [{'event_id': first, 'message_id': second_note},
                                                       {'event_id': second, 'message_id': first_note}]), 'owner_note_unread')
        self.refused(self.clear(ctx, [first, second], [{'event_id': first, 'message_id': first_note}]), 'owner_note_unread')
        self.refused(self.clear(ctx, [blank], [{'event_id': first, 'message_id': first_note}]), 'validation_error')
        self.assertEqual(self.pending(ctx), {blank, first, second})
        self.assertEqual(self.clear(ctx, [blank]).status, 'ok')
        self.assertEqual(self.clear(ctx, [first, second], [{'event_id': first, 'message_id': first_note},
                                                           {'event_id': second, 'message_id': second_note}]).status, 'ok')
        self.assertEqual(self.pending(ctx), {first, second})  # Both full inputs still need handling.

    def test_available_events_are_cleared_and_unavailable_ids_are_reported_in_order(self):
        ctx = self.coordinator()
        _, first, _ = self.answered(ctx, 'partial-one')
        _, hidden, _ = self.answered(ctx, 'partial-hidden')
        _, second, _ = self.answered(ctx, 'partial-two')
        unknown, absent = 900001, 900002
        self.inbox.event_visible = lambda caller, row, uow: row['id'] != hidden
        self.inbox.host.active_event_claim = lambda agent, identity, uow: identity == hidden
        result = self.clear(ctx, [unknown, second, hidden, absent, first], [{'event_id': hidden}, {'event_id': unknown}])
        self.assertEqual(result.status, 'ok', result.error)
        self.assertEqual(plain(result.data), {'acknowledged': [second, first], 'unavailable': [unknown, hidden, absent]})
        self.assertEqual(self.pending(ctx), {hidden})
        unavailable = self.clear(ctx, [unknown, hidden, absent])
        self.refused(unavailable, 'not_found')
        self.assertEqual(unavailable.error['message'], 'Inbox item is unavailable')
        again = self.clear(ctx, [first, second])
        self.assertEqual((again.status, plain(again.data)), ('ok', {'acknowledged': [first, second]}))

    def test_available_events_keep_whole_batch_refusals(self):
        ctx = self.coordinator()
        _, blank, _ = self.answered(ctx, 'partial-blank')
        _, commented, note = self.answered(ctx, 'partial-commented', 'Please check this.')
        unknown = 900003
        failure = self.clear(ctx, [unknown, blank, commented])
        self.refused(failure, 'owner_note_unread')
        self.assertEqual(self.pending(ctx), {blank, commented})
        bad_reference = self.clear(ctx, [unknown, blank], [{'event_id': unknown + 1}])
        self.refused(bad_reference, 'validation_error')
        self.assertEqual(self.pending(ctx), {blank, commented})
        self.inbox.host.active_event_claim = lambda agent, identity, uow: identity == blank
        owned = self.clear(ctx, [unknown, blank, commented], [{'event_id': commented, 'message_id': note}])
        self.refused(owned, 'event_owned_by_assignment')
        self.assertEqual(self.pending(ctx), {blank, commented})

    def test_a_returned_report_needs_its_own_new_note(self):
        ctx = self.coordinator()
        signoff, event, note = self.answered(ctx, 'again', 'First comment')
        self.assertEqual(self.clear(ctx, [event], [{'event_id': event, 'message_id': note}]).status, 'ok')
        # A later note on the same report is not the response the older event delivered.
        with self.db.transaction() as uow:
            self.assertEqual(self.inbox.expected_note(
                uow.connection.execute('SELECT * FROM inbox_events WHERE id=?', (event,)).fetchone(), uow), (note, False))

    def legacy(self, ctx, event):
        """A copy of ``event`` as it was recorded before note ids were kept (events are immutable, so it is a new row)."""
        with self.db.transaction() as uow:
            row = uow.connection.execute('SELECT * FROM inbox_events WHERE id=?', (event,)).fetchone()
            cursor = uow.connection.execute('INSERT INTO inbox_events(project_id,source_type,source_id,event_type,summary,visibility_json,'
                "created_at) VALUES(?,?,?,?,?,'{}',?)", (row['project_id'], row['source_type'], row['source_id'], row['event_type'],
                row['summary'], row['created_at']))
            uow.connection.execute('INSERT INTO inbox_deliveries(agent_id,event_id) VALUES(?,?)', (ctx.principal_id, cursor.lastrowid))
            return cursor.lastrowid

    def test_an_event_recorded_before_note_ids_were_kept(self):
        ctx = self.coordinator()
        signoff, event, note = self.answered(ctx, 'old', 'Older comment')
        older = self.legacy(ctx, event)
        newer = self.legacy(ctx, event)
        # Two responses for one Signoff: the older cannot be tied to a note, so it is settled after the history is reviewed.
        refusal = self.clear(ctx, [older])
        self.refused(refusal, 'owner_note_unread')
        self.assertIn('signoffs_notes_list', refusal.error['message'])
        self.assertEqual(self.clear(ctx, [older], [{'event_id': older, 'reviewed_history': True}]).status, 'ok')
        # The latest one is unambiguous: the Signoff's decision names the note.
        self.refused(self.clear(ctx, [newer]), 'owner_note_unread')
        self.assertEqual(self.clear(ctx, [newer], [{'event_id': newer, 'message_id': note}]).status, 'ok')

    def test_a_new_report_replaces_the_unacknowledged_one(self):
        ctx = self.coordinator()
        first = self.posted(ctx)
        # The same report again is the same request.
        self.assertEqual(self.posted(ctx)['id'], first['id'])
        second = self.posted(ctx, form={'title': 'Daily report, 13 Nov'})
        self.assertNotEqual(second['id'], first['id'])
        self.assertEqual((self.state(first['id']), self.state(second['id'])), ('cancelled', 'pending'))
        self.assertEqual(second['preview']['replaces_id'], first['id'])
        # An acknowledged report is left alone: the next one is simply new.
        self.assertEqual(self.respond(second).status, 'ok')
        third = self.posted(ctx, form={'title': 'Daily report, 14 Nov'})
        self.assertEqual((self.state(second['id']), self.state(third['id'])), ('answered', 'pending'))
        self.assertNotIn('replaces_id', third['preview'])
        # A question under a key is still never replaced silently.
        question = {'title': 'Choose a date', 'kind': 'question', 'explanation': 'Which date?', 'selection_mode': 'none'}
        self.assertEqual(self.post(ctx, key='date', form=question).status, 'ok')
        self.refused(self.post(ctx, key='date', form={**question, 'title': 'Choose another date'}), 'request_conflict')
        self.refused(self.post(ctx, key='date'), 'request_conflict')

    def test_it_is_announced_once_and_never_in_the_daily_summary(self):
        self.signoffs.clock = lambda: MORNING
        signoff = self.posted(self.coordinator())
        self.signoffs.notifications.tick()
        delivered = self.signoffs.notifications.deliveries(self.ctx)['items']
        self.assertEqual([(item['kind'], [row['id'] for row in item['items']]) for item in delivered],
                         [('individual', [signoff['id']])])
        for moment in (MORNING, NEXT_DAY):
            self.signoffs.clock = lambda moment=moment: moment
            self.signoffs.notifications.tick()
        with self.db.read() as uow:
            kinds = [row[0] for row in uow.connection.execute('SELECT kind FROM signoff_notifications')]
            pending = uow.connection.execute('SELECT next_notify_at FROM signoff_attention WHERE signoff_id=?',
                                             (signoff['id'],)).fetchone()[0]
        self.assertEqual(kinds, ['individual'])
        self.assertIsNone(pending)

    def test_it_is_counted_as_something_to_read_not_a_decision(self):
        ctx = self.coordinator()
        self.posted(ctx)
        question = {'title': 'Choose a date', 'kind': 'question', 'explanation': 'Which date?', 'selection_mode': 'none'}
        self.assertEqual(self.post(ctx, key='date', form=question).status, 'ok')
        overview = self.signoffs.notifications.overview(self.ctx)
        counts = {row['name']: row for row in overview['projects']}['Global']
        self.assertEqual((counts['signoffs'], counts['to_read'], counts['total'], counts['urgent']), (1, 1, 1 + counts['tasks'], 0))
        listing = self.invoke('signoffs_list', {'states': ['pending']})
        self.assertEqual((listing['counts']['pending'], listing['to_read']), (2, 1))
        self.assertEqual(sorted(row['input_kind'] for row in listing['items']), ['acknowledge', 'question'])


class AcknowledgeCommentTests(unittest.TestCase):
    """The comment box is the Signoff's private conversation, on the real private-message path."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.runtime = chats.build_runtime(Path(directory.name))
        self.addCleanup(self.runtime.database.close)

    def test_commenting_and_acknowledging_are_independent(self):
        runtime = self.runtime
        signoff = chats.invoke(runtime, 'signoffs_input_create', {'request_key': 'daily-report', 'form': REPORT, 'report_task': chats.report_task(runtime)},
                               ctx=runtime.coordinator)['signoff']
        source = chats.source(signoff)
        say = lambda text, ctx=None: chats.invoke(runtime, 'owner_conversation_send', {'source': source, 'text': text}, ctx=ctx)
        say('Why was the invoice late?')
        # A comment acknowledges nothing, and the item is in the owner's queue as something to read.
        item = next(row for row in queue(runtime, runtime.owner)['items'] if row.get('signoff_id') == signoff['id'])
        self.assertTrue(item['to_read'])
        current = chats.invoke(runtime, 'signoffs_get', {'signoff_id': signoff['id']})['signoff']
        self.assertEqual(current['state'], 'pending')
        result = runtime.signoffs.respond(runtime.owner, signoff['id'], proposal_revision=current['proposal_revision'],
            payload_hash=current['payload_hash'], expected_status_revision=current['status_revision'], idempotency_key=new_id())
        self.assertEqual(result.status, 'ok', result.error)
        # The conversation stays open after the acknowledgement, in both directions.
        say('The supplier sent it on the 11th.', runtime.coordinator)
        say('Fine, thanks.')
        messages = chats.invoke(runtime, 'owner_conversation_get', {'source': source}, ctx=runtime.coordinator)['messages']
        self.assertEqual([message['body'] for message in messages],
                         ['Why was the invoice late?', 'The supplier sent it on the 11th.', 'Fine, thanks.'])
        self.assertFalse(any(row.get('signoff_id') == signoff['id'] for row in queue(runtime, runtime.owner)['items']))


if __name__ == '__main__':
    unittest.main()

    def test_the_owner_can_mark_a_read_item_unread_again(self):
        runtime = self.runtime
        signoff = chats.invoke(runtime, 'signoffs_input_create', {'request_key': 'daily-report', 'form': REPORT, 'report_task': chats.report_task(runtime)},
                               ctx=runtime.coordinator)['signoff']
        listed = lambda change=None: [row for row in queue(runtime, runtime.owner, change)['items'] if row.get('signoff_id') == signoff['id']]
        key = listed()[0]['id']
        self.assertEqual(listed({'viewed': [key]}), [])
        # Unviewing forgets the marker, so it is new again; the Signoff itself is untouched.
        self.assertEqual([row['id'] for row in listed({'unviewed': [key]})], [key])
        self.assertEqual(chats.invoke(runtime, 'signoffs_get', {'signoff_id': signoff['id']})['signoff']['state'], 'pending')
        self.assertEqual(listed({'viewed': [key]}), [])
        # An ID the owner could not see is ignored rather than stored.
        self.assertEqual(listed({'unviewed': ['signoff:unknown:1:x']}), [])

