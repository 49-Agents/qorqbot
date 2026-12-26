"""Offline outage, notification and real-flock checks; never touch live services."""
import contextlib
import fcntl
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib.util
import io
import json
from pathlib import Path
import socket
import tempfile
import threading
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('watchdog', Path(__file__).with_name('watchdog.py'))
w = importlib.util.module_from_spec(spec)
spec.loader.exec_module(w)


@contextlib.contextmanager
def unlocked():
    yield True


class WatchdogTests(unittest.TestCase):
    def tick(self, previous, status='connection_failed', *, now=10030, **kwargs):
        return w.tick({}, previous, check=lambda _: status, save=lambda _: None,
                      clock=lambda: now, now=now, lock=unlocked, **kwargs)

    def test_two_failures_and_persist_before_restart(self):
        first, restart = w.decide({}, 'connection_failed', 10000)
        self.assertFalse(restart)
        saved = []
        def restart(_):
            self.assertTrue(saved[-1]['restart_attempted'])
            self.assertEqual(saved[-1]['last_restart_at'], 10030)
            return 'healthy'
        state = w.tick({}, first, check=lambda _: 'connection_failed', lock=unlocked,
                       save=lambda s: saved.append(dict(s)), restart=restart,
                       now=10030, clock=lambda: 10030)
        self.assertEqual(state['status'], 'healthy')
        self.assertFalse(state['restart_attempted'])

    def test_healthy_and_stale_samples_break_streak(self):
        first, _ = w.decide({}, 'connection_failed', 10000)
        healthy, _ = w.decide(first, 'healthy', 10030)
        self.assertFalse(w.decide(healthy, 'connection_failed', 10060)[1])
        self.assertFalse(w.decide(first, 'connection_failed', 10121)[1])

    def test_login_and_configuration_never_restart(self):
        for status in ('login_required', 'configuration_error'):
            with self.subTest(status=status):
                state = self.tick({}, status, restart=lambda _: self.fail('must not restart'))
                self.assertTrue(state['restart_attempted'])
                self.assertFalse(w.decide(state, 'connection_failed', 10060)[1])

    def test_cooldown_and_clock_rollback(self):
        previous = {'last_restart_at': 10000, 'failures': 1, 'last_failure_at': 11000}
        self.assertFalse(w.decide(previous, 'connection_failed', 11030)[1])
        previous['last_failure_at'] = 12000
        self.assertTrue(w.decide(previous, 'connection_failed', 12030)[1])
        previous['last_restart_at'] = 13000
        self.assertFalse(w.decide(previous, 'connection_failed', 12030)[1])

    def test_failed_recovery_latches_and_alerts_once_then_resolves(self):
        first, _ = w.decide({}, 'connection_failed', 10000)
        state = self.tick(first, restart=lambda _: 'connection_failed')
        self.assertEqual(state['status'], 'needs_attention')
        events = []
        w.report_attention(state, events.append)
        state = self.tick(state, now=10060, restart=lambda _: self.fail('latched'))
        w.report_attention(state, events.append)
        self.assertEqual([e['state'] for e in events], ['firing'])
        state = self.tick(state, 'healthy', now=10090)
        w.report_attention(state, events.append)
        w.report_attention(state, events.append)
        self.assertEqual([e['state'] for e in events], ['firing', 'resolved'])
        self.assertFalse(state['restart_attempted'])

    def test_busy_sender_cannot_hide_crash_or_consume_restart(self):
        with tempfile.TemporaryDirectory() as directory:
            lock_path = Path(directory) / 'lock'
            lock_path.touch()
            checks, events = [], []
            with lock_path.open('rb') as owner:
                fcntl.flock(owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
                def check(_):
                    checks.append(True)
                    return 'connection_failed'
                state = {}
                for now in (10000, 10030, 10060, 10090, 10120, 10150):
                    state = w.tick({}, state, check=check, save=lambda _: None,
                                   lock=lambda: w.browser_lock(lock_path, wait=0),
                                   restart=lambda _: self.fail('sender lock held'),
                                   now=now, clock=lambda: now)
                    w.report_attention(state, events.append)
                self.assertEqual(len(checks), 6)
                self.assertEqual(state['status'], 'needs_attention')
                self.assertFalse(state.get('restart_attempted', False))
                self.assertEqual(len(events), 1)
            def restart(_):
                with lock_path.open('rb') as other:
                    with self.assertRaises(BlockingIOError):
                        fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return 'healthy'
            state = w.tick({}, state, check=check, save=lambda _: None,
                           lock=lambda: w.browser_lock(lock_path, wait=0), restart=restart,
                           now=10180, clock=lambda: 10180)
            self.assertEqual(state['status'], 'healthy')
            self.assertNotIn('lock_wait_since', state)

    def test_health_rechecked_after_lock_before_restart(self):
        first, _ = w.decide({}, 'connection_failed', 10000)
        statuses = iter(('connection_failed', 'healthy'))
        state = w.tick({}, first, check=lambda _: next(statuses), save=lambda _: None,
                       lock=unlocked, restart=lambda _: self.fail('already recovered'),
                       now=10030, clock=lambda: 10030)
        self.assertEqual(state['status'], 'healthy')

    def test_missing_lock_never_created(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'missing'
            with self.assertRaises(FileNotFoundError):
                with w.browser_lock(path, wait=0):
                    self.fail('missing lock must refuse')
            self.assertFalse(path.exists())

    def test_notifications_retry_without_marking_failed_delivery_successful(self):
        state = {'status': 'login_required'}
        def fail(_):
            raise OSError('secret should never appear in state')
        w.report_attention(state, fail)
        self.assertEqual(state['notification_status'], 'failed')
        self.assertNotIn('alert_state', state)
        events = []
        w.report_attention(state, events.append)
        w.report_attention(state, events.append)
        self.assertEqual(len(events), 1)
        self.assertEqual(state['notification_status'], 'queued')
        self.assertNotIn('secret', json.dumps(state))

    def test_no_unsolicited_recovery_notice(self):
        w.report_attention({'status': 'healthy'}, lambda _: self.fail('no previous outage'))

    def test_lost_acknowledgement_is_resolved_even_without_known_delivery(self):
        state = {'status': 'needs_attention'}
        saved, events = [], []
        def lost_ack(event):
            self.assertEqual(saved[-1]['alert_pending'], event['state'])
            events.append(event['state'])
            raise TimeoutError('gateway accepted but response was lost')
        save = lambda s: saved.append(dict(s))
        w.report_attention(state, lost_ack, save)
        state['status'] = 'healthy'
        w.report_attention(state, lost_ack, save)
        w.report_attention(state, lambda e: events.append(e['state']), save)
        self.assertEqual(events, ['firing', 'resolved', 'resolved'])
        self.assertEqual(state['alert_state'], 'resolved')
        self.assertNotIn('alert_pending', state)

    def test_check_only_never_locks_saves_restarts_or_notifies(self):
        with patch.object(w, 'runtime', return_value={}), \
             patch.object(w, 'probe', return_value='healthy'), \
             patch.object(w, 'browser_lock', side_effect=AssertionError('lock')), \
             patch.object(w, 'save_state', side_effect=AssertionError('save')), \
             patch.object(w, 'report_attention', side_effect=AssertionError('alert')), \
             patch('sys.argv', ['watchdog', '--check-only']):
            w.main()

    def test_state_private_health_public_and_minimal(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'state.json'
            state = {'failures': 1, 'last_restart_at': 10000, 'checked_at': 10030,
                     'probe': 'connection_failed', 'status': 'first_failure', 'private': 'not published'}
            w.save_state(state, path)
            self.assertEqual(w.load_state(path), state)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            health = path.with_name('health.json')
            w.publish_health(state, 'account', health)
            self.assertEqual(health.stat().st_mode & 0o777, 0o644)
            self.assertNotIn('private', health.read_text())
            for bad in ('broken', float('nan')):
                path.write_text(json.dumps({'failures': bad}))
                with self.assertRaises(ValueError):
                    w.load_state(path)


AGENT_ID = '6f1d2c3e-4b5a-4c7d-8e9f-0a1b2c3d4e5f'
OK_REPLY = {'status': 'ok', 'data': {'message': {'id': 'stand-in-message'}}}
RECIPIENTS_REPLY = {'status': 'ok', 'data': {'items': [{'agent_id': '11111111-2222-4333-8444-555555555555', 'name': 'Other'},
                                                      {'agent_id': AGENT_ID, 'name': 'Ordubashy'}], 'projects': []}}


class StandInService:
    """A loopback stand-in for the Qorqbot service: records every request and answers from a queue."""

    def __init__(self, replies=()):
        self.requests = []
        self.replies = list(replies)
        service = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get('Content-Length', '0'))
                body = self.rfile.read(length)
                service.requests.append({'path': self.path, 'headers': dict(self.headers.items()),
                                         'body': json.loads(body)})
                default = RECIPIENTS_REPLY if self.path.endswith('/agents_message_recipients') else OK_REPLY
                code, reply = service.replies.pop(0) if service.replies else (200, default)
                payload = json.dumps(reply).encode()
                self.send_response(code)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.url = 'http://127.0.0.1:%d' % self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={'poll_interval': 0.01}, daemon=True)
        self.thread.start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(2)


def unused_url():
    with socket.socket() as probe:
        probe.bind(('127.0.0.1', 0))
        return 'http://127.0.0.1:%d' % probe.getsockname()[1]


class AlertMessageTests(unittest.TestCase):
    """The incident reaches the configured Ordubashy through the local service's message operation."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.config = self.root / 'notify.json'

    def service(self, replies=()):
        service = StandInService(replies)
        self.addCleanup(service.close)
        return service

    def configure(self, url, **extra):
        self.config.write_text(json.dumps({'qorqbot_url': url, 'ordubashy_agent_id': AGENT_ID, **extra}))

    def send(self, event):
        w.notify_owner(event, self.config)

    def test_firing_sends_one_message(self):
        service = self.service()
        self.configure(service.url)
        state = {'status': 'needs_attention'}
        w.report_attention(state, self.send)
        self.assertEqual(len(service.requests), 1)
        request = service.requests[0]
        self.assertEqual(request['path'], '/api/root/operations/agents_message_send')
        self.assertEqual(request['headers']['Origin'], service.url)
        self.assertEqual(request['headers']['Content-Type'], 'application/json')
        self.assertNotIn('Authorization', request['headers'])
        body = request['body']
        self.assertEqual(set(body), {'to_agent_id', 'message', 'idempotency_key'})
        self.assertEqual(body['to_agent_id'], AGENT_ID)
        self.assertIn('Outlook sender unavailable', body['message'])
        self.assertIn('Outlook is not responding or requires attention.', body['message'])
        self.assertIn('queued does not mean sent', body['message'])
        self.assertIn('outlook-browser-health', body['message'])
        self.assertTrue(0 < len(body['idempotency_key']) <= 200)
        self.assertEqual(state['alert_state'], 'firing')
        self.assertEqual(state['notification_status'], 'queued')
        self.assertNotIn('alert_pending', state)

    def test_repeat_while_firing_sends_none(self):
        service = self.service()
        self.configure(service.url)
        state = {'status': 'login_required'}
        for _ in range(4):
            w.report_attention(state, self.send)
        self.assertEqual(len(service.requests), 1)

    def test_resolved_sends_one(self):
        service = self.service()
        self.configure(service.url)
        state = {'status': 'needs_attention'}
        w.report_attention(state, self.send)
        state['status'] = 'healthy'
        w.report_attention(state, self.send)
        w.report_attention(state, self.send)
        self.assertEqual(len(service.requests), 2)
        firing, resolved = (request['body'] for request in service.requests)
        self.assertIn('Outlook sender recovered', resolved['message'])
        self.assertIn('The Outlook mailbox responds again.', resolved['message'])
        self.assertIn('outlook-browser-health', resolved['message'])
        self.assertNotEqual(firing['idempotency_key'], resolved['idempotency_key'])
        self.assertEqual(state['alert_state'], 'resolved')

    def test_each_incident_has_its_own_key(self):
        service = self.service()
        self.configure(service.url)
        state = {'status': 'cooldown'}
        w.report_attention(state, self.send)
        state['status'] = 'healthy'
        w.report_attention(state, self.send)
        state['status'] = 'cooldown'
        w.report_attention(state, self.send)
        keys = [request['body']['idempotency_key'] for request in service.requests]
        self.assertEqual(len(keys), 3)
        self.assertEqual(len(set(keys)), 3)

    def test_unreachable_service_keeps_alert_pending_and_retries(self):
        self.configure(unused_url())
        state = {'status': 'needs_attention'}
        saved = []
        w.report_attention(state, self.send, lambda current: saved.append(dict(current)))
        self.assertEqual(state['notification_status'], 'failed')
        self.assertEqual(state['alert_pending'], 'firing')
        self.assertNotIn('alert_state', state)
        self.assertEqual(saved[-1]['alert_pending'], 'firing')
        service = self.service()
        self.configure(service.url)
        w.report_attention(state, self.send)
        w.report_attention(state, self.send)
        self.assertEqual(len(service.requests), 1)
        self.assertEqual(state['alert_state'], 'firing')
        self.assertEqual(state['notification_status'], 'queued')
        self.assertNotIn('alert_pending', state)

    def test_refused_message_is_retried_with_the_same_key(self):
        refusal = (404, {'status': 'error', 'error': {'code': 'not_found', 'message': 'No such agent'}})
        service = self.service([refusal, (500, {'status': 'error'}), (200, {'status': 'error'})])
        self.configure(service.url)
        state = {'status': 'needs_attention'}
        for _ in range(4):
            w.report_attention(state, self.send)
        self.assertEqual(len(service.requests), 4)
        self.assertEqual(len({request['body']['idempotency_key'] for request in service.requests}), 1)
        self.assertEqual(state['alert_state'], 'firing')
        self.assertNotIn('alert_pending', state)

    def test_lost_answer_is_retried_with_the_same_key_and_a_new_incident_gets_a_new_one(self):
        service = self.service()
        self.configure(service.url)
        state = {'status': 'needs_attention'}
        saved = []
        def lost_answer(event):
            self.send(event)
            raise TimeoutError('the service answered but the answer was lost')
        w.report_attention(state, lost_answer, lambda current: saved.append(dict(current)))
        self.assertEqual(state['notification_status'], 'failed')
        w.report_attention(state, self.send, lambda current: saved.append(dict(current)))
        self.assertEqual(len(service.requests), 2)
        self.assertEqual(service.requests[0]['body']['idempotency_key'], service.requests[1]['body']['idempotency_key'])
        state['status'] = 'healthy'
        w.report_attention(state, self.send)
        self.assertEqual(len(service.requests), 3)
        self.assertNotEqual(service.requests[1]['body']['idempotency_key'], service.requests[2]['body']['idempotency_key'])

    def test_key_is_saved_with_the_pending_alert_before_the_call(self):
        service = self.service()
        self.configure(service.url)
        state, saved = {'status': 'needs_attention'}, []
        w.report_attention(state, self.send, lambda current: saved.append(dict(current)))
        self.assertEqual(saved[0]['alert_pending'], 'firing')
        self.assertTrue(saved[0].get('alert_id'))
        self.assertIn(saved[0]['alert_id'], service.requests[0]['body']['idempotency_key'])

    def test_message_body_carries_no_secret(self):
        service = self.service()
        secret = self.root / 'old-secret'
        secret.write_text('test-only-secret-value')
        secret.chmod(0o600)
        self.configure(service.url, socket_path=str(self.root / 'old.sock'), secret_file=str(secret))
        state = {'status': 'needs_attention'}
        w.report_attention(state, self.send)
        state['status'] = 'healthy'
        w.report_attention(state, self.send)
        self.assertEqual(len(service.requests), 2)
        for request in service.requests:
            raw = json.dumps(request['body']) + json.dumps(request['headers'])
            self.assertNotIn('test-only-secret-value', raw)
            self.assertNotIn('secret', request['body'])
            self.assertNotIn(AGENT_ID, request['body']['message'])
            self.assertNotIn(service.url, request['body']['message'])
            self.assertNotIn(str(self.root), raw)
        self.assertNotIn('test-only-secret-value', json.dumps(state))
        self.assertNotIn(AGENT_ID, json.dumps(state))

    def test_the_old_gateway_keys_are_not_read(self):
        secret = self.root / 'old-secret'
        secret.write_text('test-only-secret-value')
        secret.chmod(0o600)
        self.config.write_text(json.dumps({'socket_path': str(self.root / 'old.sock'), 'secret_file': str(secret)}))
        with self.assertRaises(Exception):
            w.notify_owner({'event_key': 'outlook-browser-health', 'state': 'firing', 'title': 'T', 'text': 'X',
                            'reason': 'R', 'alert_id': 'a'}, self.config)
        state = {'status': 'needs_attention'}
        w.report_attention(state, self.send)
        self.assertEqual(state['notification_status'], 'failed')
        self.assertEqual(state['alert_pending'], 'firing')

    def test_bad_service_address_or_agent_id_sends_nothing(self):
        service = self.service()
        for url, agent in ((service.url + '/path', AGENT_ID), (service.url, 'not-a-uuid'), ('ftp://127.0.0.1:1', AGENT_ID),
                           ('http://user@127.0.0.1:1', AGENT_ID), (service.url, 42)):
            with self.subTest(url=url, agent=agent):
                self.config.write_text(json.dumps({'qorqbot_url': url, 'ordubashy_agent_id': agent}))
                state = {'status': 'needs_attention'}
                w.report_attention(state, self.send)
                self.assertEqual(state['notification_status'], 'failed')
        self.assertEqual(service.requests, [])

    def test_a_redirect_is_not_followed(self):
        service = self.service()
        class Redirect(BaseHTTPRequestHandler):
            def do_POST(self):
                self.send_response(307)
                self.send_header('Location', service.url + '/api/root/operations/agents_message_send')
                self.send_header('Content-Length', '0')
                self.end_headers()
            def log_message(self, *args):
                pass
        server = ThreadingHTTPServer(('127.0.0.1', 0), Redirect)
        thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': 0.01}, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 2)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.configure('http://127.0.0.1:%d' % server.server_address[1])
        state = {'status': 'needs_attention'}
        w.report_attention(state, self.send)
        self.assertEqual(state['notification_status'], 'failed')
        self.assertEqual(service.requests, [])

    def test_firing_then_resolved_through_ticks_sends_once_each(self):
        service = self.service()
        self.configure(service.url)
        first, _ = w.decide({}, 'connection_failed', 10000)
        state = w.tick({}, first, check=lambda _: 'connection_failed', save=lambda _: None, lock=unlocked,
                       restart=lambda _: 'connection_failed', now=10030, clock=lambda: 10030)
        for now in (10060, 10090, 10120):
            state = w.tick({}, state, check=lambda _: 'connection_failed', save=lambda _: None, lock=unlocked,
                           restart=lambda _: self.fail('latched'), now=now, clock=lambda: now)
            w.report_attention(state, self.send)
        self.assertEqual(len(service.requests), 1)
        for now in (10150, 10180):
            state = w.tick({}, state, check=lambda _: 'healthy', save=lambda _: None, lock=unlocked,
                           now=now, clock=lambda: now)
            w.report_attention(state, self.send)
        self.assertEqual(len(service.requests), 2)


class NotificationCheckTests(unittest.TestCase):
    """``--check-notifications`` reads the recipients and sends nothing."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.config = Path(directory.name) / 'notify.json'

    def run_check(self, url, agent=AGENT_ID):
        self.config.write_text(json.dumps({'qorqbot_url': url, 'ordubashy_agent_id': agent}))
        output = io.StringIO()
        with patch.object(w, 'NOTIFY_CONFIG', self.config), \
             patch.object(w, 'runtime', side_effect=AssertionError('runtime')), \
             patch.object(w, 'save_state', side_effect=AssertionError('save')), \
             patch.object(w, 'browser_lock', side_effect=AssertionError('lock')), \
             patch('sys.argv', ['watchdog', '--check-notifications']), \
             contextlib.redirect_stdout(output):
            try:
                w.main()
            except SystemExit as stop:
                return stop.code, output.getvalue()
        return None, output.getvalue()

    def service(self, replies=()):
        service = StandInService(replies)
        self.addCleanup(service.close)
        return service

    def test_reachable_when_the_service_answers_and_lists_the_configured_agent(self):
        service = self.service()
        code, output = self.run_check(service.url)
        self.assertIsNone(code)
        self.assertEqual(json.loads(output), {'notification_gateway': 'reachable'})
        self.assertEqual([request['path'] for request in service.requests], ['/api/root/operations/agents_message_recipients'])
        self.assertEqual(service.requests[0]['headers']['Origin'], service.url)
        self.assertEqual(service.requests[0]['body'], {})
        self.assertNotIn(AGENT_ID, output)
        self.assertNotIn(service.url, output)

    def test_configuration_error_when_the_agent_is_not_listed(self):
        other = {'status': 'ok', 'data': {'items': [{'agent_id': '11111111-2222-4333-8444-555555555555'}], 'projects': []}}
        service = self.service([(200, other)])
        code, output = self.run_check(service.url)
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(output), {'status': 'configuration_error', 'action': 'no_restart'})
        self.assertEqual([request['path'] for request in service.requests], ['/api/root/operations/agents_message_recipients'])

    def test_configuration_error_when_the_service_refuses_or_is_unreachable(self):
        service = self.service([(403, {'status': 'error', 'error': {'code': 'invalid_origin'}}),
                                (200, {'status': 'error'}), (200, ['not', 'an', 'object']),
                                (200, {'status': 'ok', 'data': None})])
        for _ in range(4):
            code, output = self.run_check(service.url)
            self.assertEqual(code, 1)
            self.assertEqual(json.loads(output), {'status': 'configuration_error', 'action': 'no_restart'})
        code, output = self.run_check(unused_url())
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(output), {'status': 'configuration_error', 'action': 'no_restart'})
        self.assertEqual({request['path'] for request in service.requests}, {'/api/root/operations/agents_message_recipients'})

    def test_configuration_error_when_the_agent_id_is_not_valid(self):
        service = self.service()
        code, output = self.run_check(service.url, agent='not-a-uuid')
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(output), {'status': 'configuration_error', 'action': 'no_restart'})
        self.assertEqual(service.requests, [])


if __name__ == '__main__':
    unittest.main()
