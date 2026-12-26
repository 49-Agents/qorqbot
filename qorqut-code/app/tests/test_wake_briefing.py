"""The startup briefing sent as the first input to a newly opened conversation, never to a resumed wake."""

import json
import sys
from contextlib import nullcontext
from dataclasses import dataclass, replace
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest import mock

from qorqut.agents import resolver as resolver_module
from qorqut.agents.roles import ORDUBASHY_ROLE
from qorqut.managed_runtime.manager import CLOSED_VIEW, ManagedError, ManagedRuntime
from qorqut.native_chat import briefing, store
from qorqut.native_chat.contracts import TYPE_TELEGRAM
from qorqut.native_chat.opener import SessionOpener, WAKE_TEXT
from qorqut_operations.contracts import DomainError

from test_managed_chat_send import AGENT, CONVERSATION, OWNER
from test_managed_codex_driver import DriverCase
from test_managed_wake import WakeCase

FRESH_CONVERSATION = '99999999-9999-4999-8999-999999999999'


@dataclass
class Context:
    project_id: str | None = None
    review_project_id: str | None = None

    def select_project(self, project):
        return replace(self, project_id=project, review_project_id=project)


class LiveResolver:
    """An inventory backed by task rows, with the same structured parts returned by the briefing readers."""

    def __init__(self, db):
        self.db = db
        self.role_id = 'worker'
        self.peer = {'agent_id': 'peer-1', 'items': [{'summary': 'Review invoices', 'blocked': False}]}
        self.health = {'principal_id': 'manager', 'configured': True, 'status': 'available'}
        self.items = []
        self.management = SimpleNamespace(startup=self.intake)
        self.activity = SimpleNamespace(startup=self.team)
        self.app = SimpleNamespace(database=db, registry=SimpleNamespace(get=lambda operation: SimpleNamespace(read=self.read)),
                                   current_context=lambda ctx, uow: ctx, authorize=lambda *args, **kwargs: None,
                                   namespace=lambda ctx, descriptor, args: 'project:' + ctx.project_id if ctx.project_id else 'global')
        self.opened = []
        self.startup_context = SimpleNamespace(bootstrap=self.inventory, app=self.app,
                                               opened=lambda *values: self.opened.append(values))

    def require_agentic_view(self):
        return SimpleNamespace(read_snapshot=nullcontext)

    def resolve_agent_config(self, principal, include_preparation=False):
        return SimpleNamespace(to_dict=lambda: {'role': {'id': self.role_id}, 'mandatory_context': {'rendered': ''}})

    def invocation_context(self, principal, project_id=None):
        return Context(project_id, project_id)

    def start_briefing(self, principal, data, *, include_material=False):
        return resolver_module.start_briefing(self, principal, data, include_material=include_material)

    def inventory(self, principal, data, *, include_material=False, room=None):
        rows = self.db.connection.execute(
            "SELECT t.id,t.title,t.status,t.revision,t.project_id FROM tasks t JOIN relationships r ON r.from_id=t.id "
            "WHERE r.to_id=? AND t.status NOT IN ('done','cancelled') AND t.archived=0 ORDER BY t.id LIMIT 5", (AGENT,))
        tasks = [dict(row) for row in rows]
        page = {'agent_id': AGENT, 'tasks': tasks, 'signoffs': [], 'inbox': [], 'unavailable': [],
                'next_cursor': 'first', 'complete': False}
        context = {'agent_id': AGENT, 'startup_inventory': page, 'context_hash': 'first'}
        result = {'rendered': '# Startup inventory\n' + json.dumps(context), 'compact': True}
        if include_material:
            result['material'] = context
        return result

    def team(self, principal, data, *, include_material=False):
        text = 'TEAM CURRENT WORK: ' + json.dumps({'peer': self.peer})
        return (text, [self.peer]) if include_material else text

    def intake(self, principal, data, *, include_material=False):
        text = 'MANAGEMENT INTAKE: ' + json.dumps({'status': self.health['status'], 'items': self.items})
        material = {'coordinator': self.health, 'items': self.items}
        return (text, material) if include_material else text

    def read(self, ctx, args, options, uow):
        return {}


class WakeBriefingTests(WakeCase):
    def setUp(self):
        for name in (__name__, 'test_managed_chat_send', 'test_managed_wake'):
            patcher = mock.patch.object(sys.modules[name], 'AGENT', 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa')
            patcher.start()
            self.addCleanup(patcher.stop)
        super().setUp()
        self.db.connection.execute('CREATE TABLE tasks(id TEXT, title TEXT, status TEXT, revision INTEGER, project_id TEXT, archived INTEGER)')
        self.db.connection.execute('CREATE TABLE relationships(project_id TEXT, from_type TEXT, from_id TEXT, role TEXT, to_id TEXT)')
        self.add_task('task-1', 'Pay creators', AGENT)
        self.runtime.resolver = LiveResolver(self.db)
        self.owner_row()
        self.managed.on_open, self.managed.on_first = None, self.bring_up
        self.resumed = True
        self.session_id = CONVERSATION
        ensure = self.managed.ensure_open
        self.managed.ensure_open = lambda *args, **kwargs: {
            **ensure(*args, **kwargs), 'session_id': self.session_id,
            'resumed': False if kwargs.get('new_conversation') else self.resumed,
        }

    def add_task(self, task_id, title, assignee):
        self.db.connection.execute('INSERT INTO tasks VALUES(?,?,?,?,?,?)', (task_id, title, 'todo', 1, None, 0))
        self.db.connection.execute('INSERT INTO relationships VALUES(?,?,?,?,?)', (None, 'task', task_id, 'assigned_to', assignee))
        self.db.connection.commit()

    def asleep(self):
        self.managed.running, self.marker = False, None
        self.managed.view = dict(CLOSED_VIEW)
        self.managed.first.clear()
        self.opener._cool.clear()

    def wake(self, source='inbox'):
        self.assertEqual(self.opener.wake(self.profile(), source, wait=True), 'live')
        text, = [text for _, text, _ in self.managed.first]
        return text

    def test_a_wake_into_an_existing_conversation_after_task_changes_has_no_briefing(self):
        self.add_task('task-2', 'Send the invoice', AGENT)
        self.runtime.resolver.peer['items'][0]['summary'] = 'File the invoice'
        self.runtime.resolver.items.append({'id': 'request-1', 'source_title': 'Approve invoice'})
        text = self.wake()
        self.assertEqual(text, WAKE_TEXT)
        self.assertNotIn('<qorqut-startup-briefing>', text)

    def test_a_wake_that_starts_a_new_conversation_carries_the_full_briefing(self):
        self.db.connection.execute("DELETE FROM native_session_owners WHERE agent_id=?", (AGENT,))
        self.db.connection.commit()
        self.resumed = False
        self.session_id = FRESH_CONVERSATION
        text = self.wake()
        self.assertTrue(text.startswith(WAKE_TEXT + '\n\n<qorqut-startup-briefing>'))
        self.assertIn('Pay creators', text)
        self.assertIn('Review invoices', text)
        # What the start told is recorded for exactly the session that was given it.
        bound = self.db.connection.execute('SELECT id FROM native_sessions WHERE ended_at IS NULL').fetchone()[0]
        self.assertEqual(self.runtime.resolver.opened, [(AGENT, bound, text)])

        # Also when a previous owner row exists, a fresh conversation started because none resumed gets the briefing.
        self.asleep()
        self.owner_row()
        self.resumed = False
        self.session_id = FRESH_CONVERSATION
        fresh_after_loss = self.wake()
        self.assertTrue(fresh_after_loss.startswith(WAKE_TEXT + '\n\n<qorqut-startup-briefing>'))
        self.asleep()
        self.resumed = True
        self.session_id = CONVERSATION
        explicit_new = self.opener.open(self.profile(), WAKE_TEXT, 'open-new-0001', new_conversation=True, notice=True)
        self.assertTrue(explicit_new)
        self.assertTrue(self.managed.first[0][1].startswith(WAKE_TEXT + '\n\n<qorqut-startup-briefing>'))
        self.assertIn('Pay creators', self.managed.first[0][1])

    def bound(self):
        return self.db.connection.execute('SELECT id FROM native_sessions WHERE ended_at IS NULL').fetchone()[0]

    def test_a_wake_of_a_session_that_is_live_before_its_first_message_delivers_and_records_the_briefing(self):
        self.resumed, self.session_id = False, FRESH_CONVERSATION
        self.managed.on_open, self.managed.on_first = self.bring_up, None
        text = self.wake()
        self.assertTrue(text.startswith(WAKE_TEXT + '\n\n<qorqut-startup-briefing>'))
        self.assertEqual(self.runtime.resolver.opened, [(AGENT, self.bound(), text)])

    def test_an_open_whose_text_did_not_go_out_is_refused_and_records_nothing(self):
        self.managed.on_open, self.managed.on_first = self.bring_up, None
        self.managed.first_error = ManagedError('host_rejected', 'The session did not take the message')
        with self.assertRaises(DomainError):
            self.opener.open(self.profile(), WAKE_TEXT, 'open-refused-0001', new_conversation=True, notice=True)
        self.assertEqual(self.runtime.resolver.opened, [])

    def test_a_60000_character_coordinator_briefing_is_delivered_whole_and_81000_is_replaced(self):
        self.assertEqual(briefing.CHARACTERS, 80_000)
        self.runtime.resolver.role_id = ORDUBASHY_ROLE
        self.resumed = False
        self.session_id = FRESH_CONVERSATION

        body_60k = '# Startup inventory\n' + ('a' * (60_000 - len('# Startup inventory\n')))
        self.assertEqual(len(body_60k), 60_000)
        with mock.patch.object(self.runtime.resolver, 'start_briefing', return_value={'rendered': body_60k}):
            text_60k = self.wake()
        self.assertEqual(text_60k, WAKE_TEXT + '\n\n' + briefing.wrap(body_60k))
        self.assertNotIn(briefing.POINTER, text_60k)

        self.asleep()
        body_81k = '# Startup inventory\n' + ('b' * (81_000 - len('# Startup inventory\n')))
        self.assertEqual(len(body_81k), 81_000)
        with mock.patch.object(self.runtime.resolver, 'start_briefing', return_value={'rendered': body_81k}):
            text_81k = self.wake()
        self.assertEqual(text_81k, WAKE_TEXT + '\n\n' + briefing.wrap(briefing.POINTER))

    def test_compaction_replace_opening_carries_the_full_briefing(self):
        self.managed.host = SimpleNamespace(record={'session_id': CONVERSATION})
        self.managed.close = lambda agent_id, mode='graceful': setattr(self.managed, 'host', None) or True

        def on_open():
            self.bring_up()
            self.managed.host = SimpleNamespace(record={'session_id': FRESH_CONVERSATION})

        self.managed.on_open = on_open
        self.managed.on_first = None
        fresh = self.opener.replace(self.profile(), CONVERSATION, lambda: '<qorqut-handoff>\nhandoff\n</qorqut-handoff>',
                                    'compaction:row-1')
        self.assertEqual(fresh, FRESH_CONVERSATION)
        sent, = [text for _, text, _ in self.managed.first]
        self.assertTrue(sent.startswith('<qorqut-handoff>\nhandoff\n</qorqut-handoff>\n\n<qorqut-startup-briefing>'))
        self.assertIn('Pay creators', sent)
        # The session was live before anything was sent to it: what it was told is still recorded, once.
        self.assertEqual(self.runtime.resolver.opened, [(AGENT, self.bound(), sent)])

    def test_telegram_wake_carries_no_briefing_on_resume_and_carries_briefing_on_new_conversation(self):
        request = self.request(TYPE_TELEGRAM, key='tg-resumed-0001', text='Owner message')
        self.arbiter.submit(request)
        self.assertEqual(self.managed.first[0][1], WAKE_TEXT)
        self.arbiter.submit(request)
        self.assertEqual(self.delivered, ['Owner message'])

        self.asleep()
        self.delivered.clear()
        self.resumed = False
        self.session_id = FRESH_CONVERSATION
        fresh_request = self.request(TYPE_TELEGRAM, key='tg-fresh-00001', text='Fresh message')
        self.arbiter.submit(fresh_request)
        notice = self.managed.first[0][1]
        self.assertIn('<qorqut-startup-briefing>', notice)
        self.assertIn('Pay creators', notice)
        self.assertNotIn('Fresh message', notice)
        self.arbiter.submit(fresh_request)
        self.assertEqual(self.delivered, ['Fresh message'])

    def test_upload_wake_carries_no_briefing_on_resume_and_carries_briefing_on_new_conversation(self):
        (self.root / 'workspace').mkdir()
        saved = self.chat.upload(OWNER, AGENT, 'upload-key-0001', None, 'notes.txt', b'owner file')
        self.assertEqual(self.managed.first[0][1], WAKE_TEXT)
        self.assertEqual(Path(saved['path']).read_bytes(), b'owner file')

        self.asleep()
        self.resumed = False
        self.session_id = FRESH_CONVERSATION
        fresh_saved = self.chat.upload(OWNER, AGENT, 'upload-key-0002', None, 'fresh.txt', b'fresh file')
        self.assertIn('<qorqut-startup-briefing>', self.managed.first[0][1])
        self.assertIn('Pay creators', self.managed.first[0][1])
        self.assertEqual(Path(fresh_saved['path']).read_bytes(), b'fresh file')

    def test_owner_chat_opens_with_its_message_alone(self):
        self.resumed = False
        self.opener.open(self.profile(), 'Owner message', 'owner-key')
        self.assertEqual([text for _, text, _ in self.managed.first], ['Owner message'])


class CodexWakeTests(DriverCase):
    def _run_codex_wake(self, *, resumed):
        session, recorder = self.make()
        session.start()
        live = []

        class Managed:
            first_message_uuid = staticmethod(ManagedRuntime.first_message_uuid)

            def ensure_open(self, profile, **kwargs):
                return {'session_id': CONVERSATION, 'resumed': resumed}

            def send_first(self, agent_id, text, message_uuid, deadline):
                session.send(text, message_uuid)
                live.append(True)

        opener = SessionOpener(SimpleNamespace(), managed_of=Managed, probe=None, registry=None, locks=None,
                               wake=lambda: None, adopt=lambda profile: None, limits=lambda: (5, .01, 1))
        opener._live = lambda profile: 'binding' if live else None
        with mock.patch.object(briefing, 'compose', return_value='Current work: write the invoice.'):
            self.assertEqual(opener._woken({'agent_id': AGENT, 'workspace': str(self.folder.resolve())},
                                           'inbox', opener._clock() + 5, 5), 'live')
        recorder.wait('turn_finished')
        first = self.inputs('turn/start')[0]['params']['input'][0]['text']
        session.close()
        return first

    def test_codex_receives_the_wake_notice_with_the_briefing_for_a_new_conversation(self):
        self.assertEqual(self._run_codex_wake(resumed=False),
                         WAKE_TEXT + '\n\n' + briefing.wrap('Current work: write the invoice.'))

    def test_codex_receives_no_briefing_when_resuming(self):
        self.assertEqual(self._run_codex_wake(resumed=True), WAKE_TEXT)


if __name__ == '__main__':
    unittest.main()
