"""The briefing sent as the first input to a waking or newly opened conversation."""
import isolated_cli_environment  # noqa: F401 - isolate before importing Qorqut

import json
import sys
from contextlib import nullcontext
from dataclasses import dataclass, replace
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest import mock

from qorqut.agents import activity as activity_module, resolver as resolver_module
from qorqut.managed_runtime.manager import CLOSED_VIEW, ManagedRuntime
from qorqut.management.service import ManagementService
from qorqut.native_chat import briefing, store
from qorqut.native_chat.contracts import TYPE_TELEGRAM
from qorqut.native_chat.opener import SessionOpener, WAKE_TEXT
from qorqut_operations.contracts import DomainError

from test_managed_chat_send import AGENT, CONVERSATION, OWNER
from test_managed_codex_driver import DriverCase
from test_managed_wake import WakeCase
from test_single_source import Fixture as TaskFixture


@dataclass
class Context:
    project_id: str | None = None
    review_project_id: str | None = None

    def select_project(self, project):
        return replace(self, project_id=project, review_project_id=project)


class LiveResolver:
    """An inventory backed by task rows, with the same structured parts returned by the briefing readers."""

    def __init__(self, db):
        self.db, self.denied = db, set()
        self.peer = {'agent_id': 'peer-1', 'items': [{'summary': 'Review invoices', 'blocked': False}]}
        self.observed = {'state': 'running', 'last_seen_at': '10:00', 'inbox': 'idle', 'next_cursor': 'first',
                         'context_hash': 'first'}
        self.health = {'principal_id': 'manager', 'configured': True, 'status': 'available'}
        self.items = []
        self.management = SimpleNamespace(startup=self.intake)
        self.activity = SimpleNamespace(startup=self.team)
        self.app = SimpleNamespace(database=db, registry=SimpleNamespace(get=lambda operation: SimpleNamespace(read=self.read)),
                                   current_context=lambda ctx, uow: ctx, authorize=self.authorize,
                                   namespace=lambda ctx, descriptor, args: 'project:' + ctx.project_id if ctx.project_id else 'global')
        self.startup_context = SimpleNamespace(bootstrap=self.inventory, app=self.app)

    def require_agentic_view(self):
        return SimpleNamespace(read_snapshot=nullcontext)

    def resolve_agent_config(self, principal, include_preparation=False):
        return SimpleNamespace(to_dict=lambda: {'role': {'id': 'worker'}, 'mandatory_context': {'rendered': ''}})

    def invocation_context(self, principal, project_id=None):
        return Context(project_id, project_id)

    def start_briefing(self, principal, data, *, include_material=False):
        return resolver_module.start_briefing(self, principal, data, include_material=include_material)

    def inventory(self, principal, data, *, include_material=False):
        rows = self.db.connection.execute(
            "SELECT t.id,t.title,t.status,t.revision,t.project_id FROM tasks t JOIN relationships r ON r.from_id=t.id "
            "WHERE r.to_id=? AND t.status NOT IN ('done','cancelled') AND t.archived=0 ORDER BY t.id LIMIT 5", (AGENT,))
        tasks = [dict(row) for row in rows]
        page = {'agent_id': AGENT, 'tasks': tasks, 'signoffs': [], 'inbox': [], 'unavailable': [],
                'next_cursor': self.observed['next_cursor'], 'complete': False}
        context = {'agent_id': AGENT, 'startup_inventory': page, 'context_hash': self.observed['context_hash']}
        result = {'rendered': '# Startup inventory\n' + json.dumps(context), 'compact': True}
        if include_material:
            result['material'] = context
        return result

    def team(self, principal, data, *, include_material=False):
        text = 'TEAM CURRENT WORK: ' + json.dumps({'peer': self.peer, **self.observed})
        return (text, [self.peer]) if include_material else text

    def intake(self, principal, data, *, include_material=False):
        text = 'MANAGEMENT INTAKE: ' + json.dumps({'status': self.health['status'], 'items': self.items})
        material = {'coordinator': self.health, 'items': self.items}
        return (text, material) if include_material else text

    def authorize(self, ctx, descriptor, refs, uow, namespace):
        if ctx.project_id in self.denied:
            raise DomainError('forbidden', 'no task access')

    def read(self, ctx, args, options, uow):
        task = uow.connection.execute('SELECT * FROM tasks WHERE id=? AND project_id IS ?',
                                      (args['task_id'], ctx.project_id)).fetchone()
        if task is None:
            raise DomainError('not_found', 'no task')
        people = uow.connection.execute('SELECT to_id FROM relationships WHERE from_id=?', (task['id'],)).fetchall()
        return {'task': {'closed': task['status'] in ('done', 'cancelled'), 'archived': bool(task['archived']),
                         'assignees': [{'id': row[0], 'name': {'other-agent': 'Nora'}.get(row[0], row[0])} for row in people]}}


class MaterialReaderTests(unittest.TestCase):
    def test_real_team_and_management_readers_separate_observations_from_work(self):
        peer = {'agent_id': 'other', 'project_name': 'Global', 'name': 'Nora', 'state': 'running',
                'last_seen_at': '10:00', 'inbox': {'state': 'idle'}, 'sessions': [],
                'current_work': {'item': {'summary': 'File invoices', 'title': None, 'blocked_reason': '', 'blocked': False},
                                 'stale': False}}
        health = {'principal_id': 'manager', 'configured': True, 'status': 'available'}
        item = {'id': 'request-1', 'source_title': 'Approve', 'attention_destination': 'management',
                'source_type': 'signoffs', 'source_id': 'signoff-1', 'deadline': None, 'disposition': 'pending',
                'source_state': 'pending'}
        db = SimpleNamespace(read=lambda: nullcontext(object()))
        activity = SimpleNamespace(runtime=SimpleNamespace(resolver=SimpleNamespace(invocation_context=lambda p: Context())),
                                   app=SimpleNamespace(database=db), allowed=lambda *args: None,
                                   list=lambda *args: {'agents': [peer], 'next_cursor': None})
        app = SimpleNamespace(database=db, policy=SimpleNamespace(agent_resolver=SimpleNamespace(
            invocation_context=lambda p, project_id=None: Context())), current_context=lambda ctx, uow: ctx,
            registry=SimpleNamespace(get=lambda name: object()), authorize=lambda *args, **kwargs: None)
        management = SimpleNamespace(app=app, list=lambda *args: {'coordinator': health, 'items': [item], 'next_cursor': None})
        principal = SimpleNamespace(id='agent')
        config = {'role': {'id': 'ordubashy'}}

        def snapshot():
            team_text, team = activity_module.AgentActivity.startup(activity, principal, config, include_material=True)
            intake_text, intake = ManagementService.startup(management, principal, config, include_material=True)
            value = {'inventory': {'startup_inventory': {'tasks': [], 'unavailable': []}},
                     'team': team, 'management': intake}
            return team_text, intake_text, briefing.projection(value)

        first_team, first_intake, first = snapshot()
        peer.update(state='asleep', last_seen_at='11:00', inbox={'state': 'pending'})
        health['status'] = 'configured_unobserved'
        second_team, second_intake, second = snapshot()
        self.assertNotEqual((first_team, first_intake), (second_team, second_intake))
        self.assertEqual(first, second)
        peer['current_work']['item']['summary'] = 'Send invoices'
        after_peer = snapshot()[2]
        self.assertNotEqual(second, after_peer)
        item['disposition'] = 'resolved'
        self.assertNotEqual(after_peer, snapshot()[2])


class RemovedTaskIntegration(TaskFixture):
    def test_reassigned_task_is_read_with_the_agents_tasks_get_authority(self):
        task = self.task(self.worker, 'Pay creators')
        self.ok(self.invoke(self.lead, 'tasks_assign', {'task_id': task['id'], 'assignee_ids': [self.lead]}))
        resolver = SimpleNamespace(startup_context=SimpleNamespace(app=self.app),
                                   invocation_context=lambda principal: self.ctx(principal.id))
        runtime = SimpleNamespace(resolver=resolver)
        old = [{'id': task['id'], 'title': task['title'], 'project_id': None}]
        lines = briefing.removed(runtime, self.worker, old, [])
        self.assertEqual(lines, [f'No longer in your open work: {task["id"]} "Pay creators": now assigned to Lead. '
                                 'Read it with tasks_get before acting on it.'])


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
        ensure = self.managed.ensure_open
        self.managed.ensure_open = lambda *args, **kwargs: {**ensure(*args, **kwargs), 'session_id': CONVERSATION}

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

    def test_the_second_unchanged_wake_has_no_briefing(self):
        self.assertIn('<qorqut-startup-briefing>', self.wake())
        self.asleep()
        self.assertEqual(self.wake(), WAKE_TEXT)

    def test_heartbeat_cursor_hash_and_inbox_changes_do_not_trigger_a_briefing(self):
        self.wake()
        self.asleep()
        self.runtime.resolver.observed.update(state='asleep', last_seen_at='11:00', inbox='pending',
                                              next_cursor='second', context_hash='second')
        self.runtime.resolver.health['status'] = 'configured_unobserved'
        self.assertEqual(self.wake(), WAKE_TEXT)

    def test_another_agents_declared_work_change_triggers_a_briefing(self):
        self.wake()
        self.asleep()
        self.runtime.resolver.peer['items'][0]['summary'] = 'File the invoice'
        self.assertIn('File the invoice', self.wake())

    def test_a_management_intake_change_triggers_a_briefing(self):
        self.wake()
        self.asleep()
        self.runtime.resolver.items.append({'id': 'request-1', 'source_title': 'Approve invoice',
                                            'attention_destination': 'management', 'source_type': 'signoffs',
                                            'source_id': 'signoff-1', 'deadline': None, 'disposition': 'pending',
                                            'source_state': 'pending'})
        self.assertIn('Approve invoice', self.wake())

    def test_reassignment_is_shown_in_the_first_wake_message(self):
        self.wake()
        self.asleep()
        self.db.connection.execute("UPDATE relationships SET to_id='other-agent' WHERE from_id='task-1'")
        self.db.connection.commit()
        text = self.wake()
        self.assertTrue(text.startswith(WAKE_TEXT + '\n\n<qorqut-startup-briefing>'))
        self.assertIn('No longer in your open work: task-1 "Pay creators": now assigned to Nora.', text)

    def test_a_new_assignment_is_in_the_next_wake(self):
        self.wake()
        self.asleep()
        self.add_task('task-2', 'Send the invoice', AGENT)
        self.assertIn('Send the invoice', self.wake())

    def test_an_open_assignment_that_moved_to_a_later_page_is_not_reported_removed(self):
        self.wake()
        self.asleep()
        for number in range(5):
            self.add_task(f'first-{number}', 'Earlier task', AGENT)
        text = self.wake()
        self.assertIn('<qorqut-startup-briefing>', text)
        self.assertNotIn('No longer in your open work: task-1', text)

    def test_an_unreadable_removed_task_does_not_reveal_its_new_owner(self):
        self.wake()
        self.asleep()
        self.db.connection.execute("UPDATE relationships SET to_id='other-agent' WHERE from_id='task-1'")
        self.db.connection.commit()
        self.runtime.resolver.denied.add(None)
        text = self.wake()
        self.assertIn('now not readable by you', text)
        self.assertNotIn('Nora', text)

    def test_an_archived_task_is_not_described_as_assigned_to_its_old_owner(self):
        self.wake()
        self.asleep()
        self.db.connection.execute("UPDATE tasks SET archived=1 WHERE id='task-1'")
        self.db.connection.commit()
        self.assertIn('task-1 "Pay creators": now archived.', self.wake())

    def test_a_task_assigned_to_nobody_is_described_as_unassigned(self):
        self.wake()
        self.asleep()
        self.db.connection.execute("DELETE FROM relationships WHERE from_id='task-1'")
        self.db.connection.commit()
        self.assertIn('task-1 "Pay creators": now unassigned.', self.wake())

    def test_a_fresh_opener_delivers_even_without_a_change(self):
        self.wake()
        self.asleep()
        old = self.opener
        self.opener = SessionOpener(self.runtime, managed_of=lambda: self.managed, probe=self.probe, registry=self.registry,
                                    locks=self.locks, wake=old._wake_backend, adopt=old._adopt, limits=old._limits,
                                    failures=old.failures)
        self.assertIn('<qorqut-startup-briefing>', self.wake())

    def test_a_failed_first_send_does_not_mark_a_briefing_delivered(self):
        self.managed.first_error = DomainError('session_closed', 'unavailable')
        with self.assertRaises(DomainError):
            self.opener.wake(self.profile(), 'inbox', wait=True)
        self.managed.first_error = None
        self.managed.first.clear()
        self.opener._cool.clear()
        self.assertIn('<qorqut-startup-briefing>', self.wake())

    def test_an_oversized_wake_briefing_uses_the_pointer(self):
        self.db.connection.execute("UPDATE tasks SET title=? WHERE id='task-1'", ('x' * briefing.CHARACTERS,))
        self.db.connection.commit()
        text = self.wake()
        self.assertIn(briefing.wrap(briefing.POINTER), text)

    def test_telegram_wake_carries_changed_briefing_and_delivers_its_message_unchanged(self):
        self.wake()
        self.asleep()
        self.db.connection.execute("UPDATE tasks SET title='Pay the whole team', revision=2 WHERE id='task-1'")
        self.db.connection.commit()
        request = self.request(TYPE_TELEGRAM, text='Owner message')
        self.arbiter.submit(request)
        notice = self.managed.first[0][1]
        self.assertIn('Pay the whole team', notice)
        self.assertNotIn('Owner message', notice)
        self.arbiter.submit(request)
        self.assertEqual(self.delivered, ['Owner message'])

    def test_upload_wake_carries_changed_briefing_and_saves_the_same_file(self):
        self.wake()
        self.asleep()
        self.db.connection.execute("UPDATE tasks SET title='Pay the whole team', revision=2 WHERE id='task-1'")
        self.db.connection.commit()
        (self.root / 'workspace').mkdir()
        saved = self.chat.upload(OWNER, AGENT, 'upload-key-0001', None, 'notes.txt', b'owner file')
        self.assertIn('Pay the whole team', self.managed.first[0][1])
        self.assertEqual(Path(saved['path']).read_bytes(), b'owner file')
        self.assertEqual(saved['binding_id'], store.live_session(self.db.connection, AGENT)['id'])
        again = self.chat.upload(OWNER, AGENT, 'upload-key-0001', saved['binding_id'], 'notes.txt', b'owner file')
        self.assertEqual(again, saved)

    def test_owner_chat_opens_with_its_message_alone(self):
        self.opener.open(self.profile(), 'Owner message', 'owner-key')
        self.assertEqual([text for _, text, _ in self.managed.first], ['Owner message'])


class CodexWakeTests(DriverCase):
    def test_codex_receives_the_wake_notice_with_the_briefing_first(self):
        session, recorder = self.make()
        session.start()
        live = []

        class Managed:
            first_message_uuid = staticmethod(ManagedRuntime.first_message_uuid)

            def ensure_open(self, profile, **kwargs):
                return {'session_id': CONVERSATION}

            def send_first(self, agent_id, text, message_uuid, deadline):
                session.send(text, message_uuid)
                live.append(True)

        opener = SessionOpener(SimpleNamespace(), managed_of=Managed, probe=None, registry=None, locks=None,
                               wake=lambda: None, adopt=lambda profile: None, limits=lambda: (5, .01, 1))
        opener._live = lambda profile: 'binding' if live else None
        opener._selected_conversation = lambda agent_id: CONVERSATION
        with mock.patch.object(briefing, 'compose', return_value=('Current work: write the invoice.', 'hash', [])):
            self.assertEqual(opener._woken({'agent_id': AGENT, 'workspace': str(self.folder.resolve())},
                                           'inbox', opener._clock() + 5, 5), 'live')
        recorder.wait('turn_finished')
        first = self.inputs('turn/start')[0]['params']['input'][0]['text']
        self.assertEqual(first, WAKE_TEXT + '\n\n' + briefing.wrap('Current work: write the invoice.'))
        session.close()


if __name__ == '__main__':
    unittest.main()
