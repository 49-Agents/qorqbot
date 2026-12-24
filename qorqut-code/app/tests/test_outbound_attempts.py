"""A calendar create whose answer is lost is recorded, and verified before the same event is created again."""
from dataclasses import replace
import hashlib
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "extensions" / "fastmail" / "code"))

import httpx

import no_real_clients  # noqa: F401 - before every product import
from qorqut_operations.contracts import DomainError, InvocationOptions, new_id, plain

from qorqut.calendar import invite
from qorqut.calendar.operations import CAPABILITY, CalendarOperations
from qorqut.composition import outbound_attempt_service as attempts
from qorqut_fastmail.calendar import FastmailCalendar
from private_thread_runtime import build_runtime, report_task
from test_calendar_invite import Policy

START, END = '2026-12-01T10:00:00+00:00', '2026-12-01T11:00:00+00:00'


class OutboundAttemptsTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.runtime = runtime = build_runtime(Path(directory.name))
        self.addCleanup(runtime.database.close)
        runtime.registry = runtime.application.registry
        report_task(runtime, 'task-one')
        self.events, self.creates, self.reads = {}, [], []
        # What the next create does: an error code, HTTP status or exception, and whether the provider made the event.
        self.failure, self.made, self.unreadable = None, True, False
        test = self

        class Provider:
            def __init__(self, identity, config, *, transport=None):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def find_created(self, calendar_id, request_key):
                test.reads.append(request_key)
                if test.unreadable:
                    raise DomainError('provider_unavailable', 'Calendar provider did not respond')
                if request_key not in test.events:
                    raise DomainError('not_found', 'No such event')
                return dict(test.events[request_key])

            def mutate(self, operation, args):
                key = args['request_key']
                test.creates.append(key)
                failure, test.failure = test.failure, None
                if failure is None or test.made:
                    # A key that already names an event answers with that event, as Google does on HTTP 409.
                    test.events.setdefault(key, {'id': key, 'title': args['title'], 'attendees': []})
                if isinstance(failure, BaseException):
                    raise failure
                if isinstance(failure, int):
                    error = DomainError('calendar_provider_error', f'Calendar provider returned HTTP {failure}')
                    error.status = failure
                    raise error
                if failure:
                    raise DomainError(failure, 'Calendar provider did not respond')
                return {'event': dict(test.events[key])}

        grants = frozenset({'read_global_context', CAPABILITY})
        self.owner = replace(runtime.owner, global_capabilities=grants)

        def profile(principal, *, connection):
            row = connection.execute('SELECT profile_json FROM agent_profiles WHERE agent_id=?',
                                     (principal.id,)).fetchone()
            return SimpleNamespace(data=json.loads(row[0])), None
        runtime.resolver = SimpleNamespace(profile=profile)
        with runtime.database.transaction() as uow:
            row = uow.connection.execute('SELECT profile_json FROM agent_profiles WHERE agent_id=?',
                                         (runtime.coordinator.principal_id,)).fetchone()
            data = json.loads(row[0])
            data['scope']['global_capabilities'] = sorted(grants)
            uow.connection.execute('UPDATE agent_profiles SET profile_json=? WHERE agent_id=?',
                                   (json.dumps(data), runtime.coordinator.principal_id))
        self.coordinator = replace(runtime.coordinator, global_capabilities=grants)
        runtime.application.policy = Policy(self.coordinator)
        CalendarOperations(runtime, config={'main': {'provider': 'google', 'email': 'owner@example.com'}},
                           providers={'google': Provider}).register()
        self.args = {'connection_id': 'main', 'calendar_id': 'primary', 'title': 'Tasting', 'start': START,
                     'end': END, 'task': 'task-one'}

    def create(self, key=None, **changes):
        return self.runtime.application.invoke(self.owner, 'calendar_event_create', {**self.args, **changes},
                                               InvocationOptions(idempotency_key=key or new_id()))

    def ok(self, **changes):
        result = self.create(**changes)
        self.assertEqual('ok', result.status, plain(result.error))
        return plain(result.data)['event']['id']

    def refused(self, code, **changes):
        result = self.create(**changes)
        self.assertEqual(code, (result.error or {}).get('code'), plain(result.data))
        return plain(result.error)

    def rows(self):
        with self.runtime.database.read() as uow:
            return [dict(row) for row in uow.connection.execute('SELECT * FROM outbound_attempts ORDER BY created_at, id')]

    def invite(self, key=None):
        """Stage one identical invitation, approve it and let it apply; returns the Signoff as it ended."""
        staged = self.runtime.application.invoke(
            self.coordinator, invite.INVITE, {**self.args, 'action': 'create', 'attendees': ['guest@example.com']},
            InvocationOptions(idempotency_key=key or new_id()))
        self.assertEqual('signoff_required', staged.status, plain(staged.error))
        signoff = plain(staged.signoff)
        approved = self.runtime.signoffs.review(
            self.owner, signoff['id'], decision='approve', proposal_revision=signoff['proposal_revision'],
            payload_hash=signoff['payload_hash'], expected_status_revision=signoff['status_revision'],
            idempotency_key=new_id())
        self.assertEqual('accepted', approved.status, plain(approved.error))
        self.runtime.signoffs.run_one(signoff['id'])
        return plain(self.runtime.signoffs.get(self.owner, signoff['id']).data)['signoff']

    def states(self):
        return [row['state'] for row in self.rows()]

    def lose(self, *, made):
        self.failure, self.made = 'provider_unavailable', made
        self.refused('provider_unavailable')
        row, = self.rows()
        self.assertEqual(('unknown', None, self.creates[0]), (row['state'], row['provider_ref'], row['request_key']))
        return row

    def test_a_lost_answer_is_recorded_without_content(self):
        row = self.lose(made=True)
        self.assertEqual(('calendar', 'calendar_event_create', 'task-one'),
                         (row['channel'], row['operation'], row['task_id']))
        self.assertEqual(['main', 'primary'], json.loads(row['target']))
        self.assertNotIn('Tasting', json.dumps(row))

    def test_an_event_found_by_its_key_is_returned_and_not_created_again(self):
        row = self.lose(made=True)
        self.assertEqual(row['request_key'], self.ok())
        self.assertEqual([row['request_key']], self.creates)
        settled, = self.rows()
        self.assertEqual(('succeeded', row['request_key']), (settled['state'], settled['provider_ref']))
        with self.runtime.database.read() as uow:
            linked = uow.connection.execute('SELECT event_id, task_id FROM calendar_event_tasks').fetchall()
        self.assertEqual([(row['request_key'], 'task-one')], [tuple(item) for item in linked])

    def test_a_found_event_that_was_deleted_is_replaced_under_the_new_key(self):
        warning = 'An earlier identical event was created and later deleted.'
        for create in ('direct', 'invitation'):
            with self.subTest(create=create):
                self.failure = 'provider_unavailable'
                if create == 'direct':
                    self.refused('provider_unavailable')
                else:
                    self.assertEqual('failed', self.invite()['state'])
                old = self.creates[-1]
                self.events[old]['status'] = 'cancelled'
                if create == 'direct':
                    result = self.create()
                    self.assertEqual('ok', result.status, plain(result.error))
                    warnings, event = list(result.warnings), plain(result.data)['event']
                else:
                    applied = self.invite()
                    self.assertEqual('applied', applied['state'])
                    warnings = applied['apply_result']['warnings']
                    event = applied['apply_result']['data']['event']
                new = self.creates[-1]
                self.assertNotEqual(old, new)
                self.assertEqual((new, [warning]), (event['id'], warnings))
                states = {row['request_key']: (row['state'], row['provider_ref']) for row in self.rows()}
                self.assertEqual((('succeeded', old), ('succeeded', new)), (states[old], states[new]))
        self.assertEqual(4, len(self.creates))

        # The same request key cannot make a new event: refused on verification, and again when the provider is asked.
        refusal = 'This create made an event that was later deleted. Use a new idempotency key to create it again.'
        self.failure = 'provider_unavailable'
        self.refused('provider_unavailable', key='same', title='Direct')
        old = self.creates[-1]
        self.events[old]['status'] = 'cancelled'
        for sent in (0, 1):
            before = len(self.creates)
            self.assertEqual(refusal, self.refused('idempotency_conflict', key='same', title='Direct')['message'])
            self.assertEqual(before + sent, len(self.creates))
            self.assertEqual('succeeded', {row['request_key']: row['state'] for row in self.rows()}[old])

        # A staged invitation cannot be staged twice under one key, so the key it will have is prepared here.
        def request_key(key):
            return hashlib.sha256(f'{self.coordinator.principal_id}:{key}'.encode()).hexdigest()

        self.args['title'] = 'Invitation'
        self.failure = 'provider_unavailable'
        self.assertEqual('failed', self.invite()['state'])
        old, mine = self.creates[-1], request_key('mine')
        self.events[mine] = {**self.events.pop(old), 'id': mine, 'status': 'cancelled'}
        with self.runtime.database.transaction() as uow:
            uow.connection.execute('UPDATE outbound_attempts SET request_key=? WHERE request_key=?', (mine, old))
        for sent in (0, 1):
            before = len(self.creates)
            ended = self.invite(key='mine' if not sent else 'again')
            if sent:
                mine = request_key('again')
            self.assertNotEqual('applied', ended['state'])
            self.assertEqual(('idempotency_conflict', refusal), (ended['error']['code'], ended['error']['message']))
            self.assertEqual(before + sent, len(self.creates))
            self.assertEqual('succeeded', {row['request_key']: row['state'] for row in self.rows()}[mine])
            self.events.setdefault(request_key('again'), {'id': request_key('again'), 'status': 'cancelled',
                                                          'title': 'Invitation', 'attendees': []})

    def test_an_absent_event_is_created_once_with_the_original_key(self):
        row = self.lose(made=False)
        self.assertEqual(row['request_key'], self.ok())
        self.assertEqual([row['request_key']] * 2, self.creates)
        self.assertEqual([row['request_key']], list(self.events))
        self.assertEqual(['succeeded'], [item['state'] for item in self.rows()])

    def test_an_unreadable_provider_refuses_and_names_the_attempt(self):
        row = self.lose(made=True)
        self.unreadable = True
        error = self.refused('outcome_unknown')
        self.assertTrue(error['retryable'])
        self.assertIn(row['id'], error['message'])
        self.assertIn('verified first', error['message'])
        self.assertEqual(1, len(self.creates))
        self.assertEqual(['unknown'], [item['state'] for item in self.rows()])

    def test_an_identical_create_after_settlement_makes_a_second_event(self):
        first = self.ok()
        second = self.ok()
        self.assertNotEqual(first, second)
        self.assertEqual(2, len(self.events))
        self.assertEqual([], self.reads)

    def test_other_content_does_not_reuse_an_unknown_attempt(self):
        self.lose(made=True)
        self.ok(title='Another tasting')
        self.assertEqual(2, len(set(self.creates)))
        self.assertEqual([], self.reads)

    def test_a_refusal_settles_the_attempt_as_failed(self):
        self.failure, self.made = 403, False
        self.refused('calendar_provider_error')
        self.assertEqual(['failed'], self.states())
        self.ok()
        self.assertEqual([], self.reads)

    def test_the_same_request_key_retries_after_a_refusal(self):
        self.failure, self.made = 400, False
        self.refused('calendar_provider_error', key='one')
        self.assertEqual('ok', self.create(key='one', title='Corrected').status)
        self.assertEqual(['succeeded'], [item['state'] for item in self.rows()])

    def test_other_content_under_an_unknown_request_key_keeps_the_record(self):
        self.failure, self.made = 'provider_unavailable', True
        self.refused('provider_unavailable', key='one')
        before = self.rows()
        self.refused('idempotency_conflict', key='one', title='Changed')
        self.assertEqual(before, self.rows())
        self.assertEqual(1, len(self.creates))

    def test_a_server_error_is_unknown_and_the_identical_create_verifies_it(self):
        self.failure = 503
        error = self.refused('calendar_provider_error')
        self.assertNotIn('details', error)
        self.assertEqual(['unknown'], self.states())
        self.assertEqual(self.creates[0], self.ok())
        self.assertEqual(1, len(self.creates))

    def test_an_unexpected_exception_leaves_the_attempt_unknown(self):
        self.failure = RuntimeError('unexpected')
        with self.assertRaises(RuntimeError):
            self.create()
        self.assertEqual(['unknown'], self.states())

    def test_a_running_call_is_refused_and_a_crashed_one_is_verified(self):
        self.lose(made=True)
        with self.runtime.database.transaction() as uow:
            uow.connection.execute("UPDATE outbound_attempts SET state='in_flight'")
        row, = self.rows()
        attempts.hold(row['id'])
        try:
            self.assertIn(row['id'], self.refused('outcome_unknown')['message'])
            self.assertEqual([], self.reads)
        finally:
            attempts.release(row['id'])
        self.assertEqual(row['request_key'], self.ok())
        self.assertEqual(1, len(self.creates))

    def test_a_lost_invitation_is_recorded_and_not_created_again(self):
        self.failure = 'provider_unavailable'
        lost = self.invite()
        self.assertEqual('failed', lost['state'])
        self.assertEqual('partial_or_uncertain', lost['error']['effect_status'])
        self.assertEqual(['unknown'], self.states())
        self.assertEqual('applied', self.invite()['state'])
        self.assertEqual(1, len(self.creates))
        self.assertEqual(['succeeded'], self.states())

    def test_an_invitation_answered_with_a_server_error_or_an_exception_is_unknown(self):
        for failure in (502, RuntimeError('unexpected')):
            self.failure = failure
            self.assertEqual('failed', self.invite()['state'])
            self.assertEqual('unknown', self.states()[-1])
            self.assertEqual('applied', self.invite()['state'])
        self.assertEqual(2, len(self.creates))

    def test_a_refused_invitation_settles_as_failed(self):
        self.failure, self.made = 403, False
        self.assertEqual('failed', self.invite()['state'])
        self.assertEqual(['failed'], self.states())

    def test_a_failing_hook_still_records_the_failed_signoff(self):
        self.failure = 'provider_unavailable'
        with patch.object(attempts, 'mark_unknown', side_effect=RuntimeError('no')):
            self.assertEqual('failed', self.invite()['state'])
        self.assertEqual([], self.rows())


class FastmailFindCreatedTests(unittest.TestCase):
    def test_it_reads_the_resource_a_create_would_have_written(self):
        calendar = 'https://caldav.fastmail.com/dav/calendars/user/owner@example.com/main/'
        seen = []

        def answer(request):
            seen.append((request.method, request.url.path))
            return httpx.Response(404)

        with FastmailCalendar('mail', {'username': 'owner@example.com', 'app_password': 'x'},
                              transport=httpx.MockTransport(answer)) as provider:
            with self.assertRaises(DomainError) as refusal:
                provider.find_created(calendar, 'abc123')
        self.assertEqual('not_found', refusal.exception.code)
        self.assertEqual([('GET', '/dav/calendars/user/owner@example.com/main/abc123.ics')], seen)
        self.assertEqual(404, refusal.exception.status)

    def test_a_failed_read_back_of_an_accepted_create_refuses_nothing(self):
        def answer(request):
            return httpx.Response(201 if request.method == 'PUT' else 404)

        with FastmailCalendar('mail', {'username': 'owner@example.com', 'app_password': 'x'},
                              transport=httpx.MockTransport(answer)) as provider:
            with self.assertRaises(DomainError) as refusal:
                provider.mutate('calendar_event_create', {
                    'calendar_id': 'https://caldav.fastmail.com/dav/calendars/user/owner@example.com/main/',
                    'request_key': 'abc123', 'title': 'Tasting', 'start': START, 'end': END})
        self.assertTrue(refusal.exception.accepted)


if __name__ == '__main__':
    unittest.main()
