"""Every id an agent reads in a tool result is the record's public id: six characters, one record, never an internal one.

The reads run over the real MCP transport (presentation, size bounding and public naming included) on a test instance, so
what these tests read is what an agent is sent. Internal ids are read straight from the store to prove they are gone from
it: no 36-character UUID and no eight-hexadecimal timeline id survives, while a provider's own ids in a calendar or mail
result are left exactly as the provider gave them. A shown id is read back through the tool that names it once the input
side translates it.
"""
import asyncio
from dataclasses import replace
import json
import re
from types import SimpleNamespace as NS
import unittest
from uuid import uuid4

from qorqut.agents.operations import AgentOperations
from qorqut.composition import public_ids as host_public_ids
from qorqut.domains.owner_inputs import OwnerInputs
from qorqut.domains.timeline import Timeline
from qorqut.inbox.private_conversations import PrivateConversations, source_key
from qorqut.inbox.service import InboxService
from qorqut.reminders.service import ReminderService
from qorqut.schedules.operations import ScheduleOperations
from qorqut.transport import mcp, mcp_presentation
from qorqut_operations.application.plans import utc_clock
from qorqut_operations.application.registry import OperationRegistry
from qorqut_operations.contracts import Principal, new_id
from qorqut_operations.records.resources import READ_OPERATIONS, RelatedResources
from qorqut_operations.timeline import filing

import test_compaction_handoff as handoff_fixture
import test_owner_inputs as owner_inputs_fixture
import test_signoff_sources as signoff_fixture
import test_single_source as fixture

DAY = '2026-11-13T10:00:00.000000Z'
UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
PUBLIC_ID = re.compile(r"[23456789abcdefghjkmnpqrstuvwxyz]{5,6}")


class Caller:
    """The transport's caller: every registered operation is exposed and allowed, and the actor is the fixture's own."""

    scope = 'agent'

    def __init__(self, context):
        self.context = context

    def exposes(self, descriptor):
        return True

    def check_operation(self, canonical_name):
        pass

    def validate_options(self, actor, canonical_name, options):
        pass

    def validate_arguments(self, actor, canonical_name, args):
        pass

    def identity(self, actor):
        return ('agent',)

    def invocation_context(self, actor, *, canonical_name, options, native_binding=None):
        return self.context


def transport(database, registry, application, context):
    instructions = NS(render=lambda key, **values: key)
    runtime = NS(database=database, registry=registry, application=application,
                 resolver=NS(require_agentic_view=lambda: NS(runtime_instructions=lambda: instructions)))
    return mcp.MCPTransport(runtime, None, None, caller=Caller(context))


def sent(result):
    """One result as the agent is sent it: the same presentation and serialization the transport's call_tool writes."""
    return mcp_presentation.serialize(mcp_presentation.finalize(result))


class TransportCase:
    """Reads one tool the way an agent calls it, and checks the text it is sent."""

    client = None
    actor = None

    def call(self, name, arguments):
        return asyncio.run(self.client._single_result(name, arguments, self.actor))

    def stored(self, sql, *parameters):
        with self.db.read() as uow:
            return [tuple(row) for row in uow.connection.execute(sql, parameters)]

    def names(self, pairs):
        return host_public_ids.names(self.db, pairs)

    def assert_public_only(self, result, internal, shown=()):
        """The agent's text holds no internal id of ``internal`` (and no UUID at all), and every ``shown`` public id."""
        text = sent(result)
        self.assertNotIn('error', result, text)
        for identity in internal:
            self.assertNotIn(identity, text, f"internal id {identity} reached the agent")
        found = UUID.search(text)
        self.assertIsNone(found, f"a UUID reached the agent: {found.group(0) if found else None}")
        for identity in shown:
            self.assertIn(identity, text, f"public id {identity} is missing from the agent's result")

    def accepted_back(self, name, arguments, key, shown):
        """The public id the read showed is taken by the matching tool: the input side translates it back."""
        back = self.call(name, {**arguments, key: shown})
        self.assertEqual(back['status'], 'ok', back)
        return back


class PublicSurfaceTests(TransportCase, fixture.Fixture):
    """A Task that arrived with an imported UUID key, its timeline and a reminder, read the way an agent reads them."""

    def setUp(self):
        super().setUp()
        runtime = NS(application=self.app, database=self.db, registry=self.registry, inbox=NS(clock=utc_clock),
                     paths=NS(runtime=None))
        Timeline(runtime).register()
        ReminderService(runtime).register()
        ScheduleOperations(runtime, runs=NS(engine=None, zone='UTC')).register()
        self.client = transport(self.db, self.registry, self.app, self.ctx(self.lead))
        self.actor = NS(principal=NS(id=self.lead, kind='agent'))
        # A Task that arrived with a caller's own id (stored Task ids are mixed: five characters, UUIDs and imported ids).
        self.legacy = str(uuid4())
        with self.db.transaction() as uow:
            uow.connection.execute(
                "INSERT INTO tasks(project_id,id,title,status,created_by,created_at,updated_at) VALUES(NULL,?,?,?,?,?,?)",
                (self.legacy, 'Imported work', 'open', self.lead, fixture.STAMP, fixture.STAMP))
        self.item = {'type': 'task', 'id': self.legacy, 'project_id': None}
        self.filed({'action': 'add', 'kind': 'decision', 'text': 'Pay on Friday'})
        # A new question is a question Signoff, so one is written as the store holds it (as test_timeline does).
        with self.db.transaction() as uow:
            made = filing.write(uow.connection, self.item, [{'action': 'ask', 'text': 'Which Friday?', 'blocking': True}],
                                [], created_by=self.lead, at=DAY)
        self.question = made['questions'][0]

    def file(self, change):
        return self.call('timeline_file', {'scope': 'global', 'item': self.item, 'changes': [change],
                                           'idempotency_key': str(uuid4())})

    def filed(self, change):
        result = self.file(change)
        self.assertEqual((result['status'], result.get('error')), ('ok', None), result)
        return result['data']

    def entries(self, action='add'):
        return self.stored(f"SELECT id FROM timeline_entries WHERE action=? AND item_type='task' AND item_id=? ORDER BY sequence",
                         action, self.legacy)

    def test_a_task_read_shows_the_tasks_public_id(self):
        result = self.call('tasks_get', {'scope': 'global', 'task_id': self.legacy})

        public = self.names([('task', self.legacy), ('record', self.lead)])
        self.assert_public_only(result, [self.legacy, self.lead], shown=[public[self.legacy], public[self.lead]])
        self.assertEqual(result['data']['task']['id'], public[self.legacy])

    def test_the_task_index_and_overview_name_every_task_and_person(self):
        for name, arguments in (('tasks_list', {'scope': 'global', 'include_closed': True}),
                                ('tasks_overview', {'include_closed': True})):
            with self.subTest(name=name):
                self.assert_public_only(self.call(name, arguments), [self.legacy, self.lead])

    def test_a_timeline_read_shows_public_entry_and_question_ids(self):
        entry = self.entries()[0][0]

        result = self.call('timeline_get', {'scope': 'global', 'item': self.item})

        public = self.names([('timeline', entry), ('task', self.legacy)])
        self.assert_public_only(result, [entry, self.legacy], shown=[public[entry], public[self.legacy]])
        # The state text an agent is given names its standing entry by the same public id, and never by the internal one.
        self.assertIn(f'- [{public[entry]}] Pay on Friday', result['data']['text'])
        self.assertEqual(result['data']['state']['decisions'][0]['id'], public[entry])
        self.assertEqual(result['data']['item']['id'], public[self.legacy])
        self.assertNotEqual(public[entry], entry)

    def test_a_question_and_the_filing_that_answered_it_show_public_ids(self):
        result = self.call('timeline_get', {'scope': 'global', 'item': self.item})
        filed = self.filed({'action': 'answer', 'question_id': self.question, 'kind': 'fact',
                            'text': 'Pay a week later'})

        public = self.names([('timeline', self.question)])
        self.assert_public_only(result, [self.question], shown=[public[self.question]])
        self.assertIn(f'- [{public[self.question]}, blocks] Which Friday?', result['data']['text'])
        self.assertEqual(filed['filed']['closed'], [public[self.question]])

    def test_a_reminder_read_shows_public_ids_only(self):
        made = self.call('schedules_message_set', {'shape': 'reminder', 'target': 'agent', 'text': 'Pay the invoice',
                                                   'recipient_id': self.lead,
                                                   'when': {'kind': 'once', 'at': '2099-01-20T09:00:00.000000Z'},
                                                   'idempotency_key': str(uuid4())})
        self.assertEqual((made['status'], made.get('error')), ('ok', None), made)
        reminder = self.stored('SELECT id FROM reminders')[0][0]

        result = self.call('schedules_list', {'shape': 'reminder'})

        public = self.names([('record', reminder)])
        self.assert_public_only(result, [reminder, self.lead], shown=[public[reminder]])

    def test_a_providers_own_ids_in_a_mail_or_calendar_result_are_left_as_they_are(self):
        # A calendar or a mail result is keyed by what the provider issued: those ids are no record of this installation
        # and stay exactly as they came. The installation's own ids in the same result are named.
        project = str(uuid4())
        with self.db.transaction() as uow:
            uow.repository('projects').insert({'id': project, 'name': 'Example', 'slug': 'example', 'workspace': 'example'})
        result = {'status': 'ok', 'data': {'events': [{'id': '8l7f4k2m3n4p5q6r', 'event_id': 'linden-20261120@google.com',
                                                       'calendar_id': 'owner@example.com', 'project_id': project}]}}
        named = mcp_presentation.named(result, self.names([('record', project)]), 'calendar_event_list')
        event = named['data']['events'][0]
        self.assertEqual((event['id'], event['event_id'], event['calendar_id']),
                         ('8l7f4k2m3n4p5q6r', 'linden-20261120@google.com', 'owner@example.com'))
        self.assertNotEqual(event['project_id'], project)
        self.assertRegex(event['project_id'], PUBLIC_ID.pattern)

    def test_a_public_id_an_agent_is_shown_is_accepted_back_by_the_tool(self):
        shown = self.call('tasks_get', {'scope': 'global', 'task_id': self.legacy})['data']['task']['id']

        back = self.accepted_back('tasks_get', {'scope': 'global'}, 'task_id', shown)

        self.assertEqual(back['data']['task']['id'], shown)

    def test_naming_a_record_twice_keeps_one_id(self):
        first = self.call('tasks_get', {'scope': 'global', 'task_id': self.legacy})
        second = self.call('tasks_get', {'scope': 'global', 'task_id': self.legacy})
        self.assertEqual(sent(first), sent(second))
        self.assertEqual(self.stored("SELECT count(*) FROM public_ids WHERE target=?", self.legacy), [(1,)])

    def test_a_result_replayed_from_its_receipt_is_named_the_same_way(self):
        key = str(uuid4())
        arguments = {'scope': 'global', 'idempotency_key': key, 'title': 'A note on imported work',
                     'parent_id': self.legacy}

        first = self.call('tasks_create', arguments)
        replayed = self.call('tasks_create', arguments)

        self.assertEqual((first['status'], replayed['status']), ('ok', 'ok'), first)
        # A receipt stores the result as the JSON it was; the same result comes back with the same ids named.
        self.assertEqual(json.loads(sent(first)), json.loads(sent(replayed)))
        self.assert_public_only(replayed, [self.legacy], shown=[self.names([('task', self.legacy)])[self.legacy]])


class RecordListSurfaceTests(TransportCase, fixture.Fixture):
    """The records of one extension type across the scopes a caller may read: each one a Task, named as the Task reads name it."""

    def setUp(self):
        super().setUp()
        self.project = str(uuid4())
        with self.db.transaction() as uow:
            uow.repository('projects').insert({'id': self.project, 'name': 'Example', 'slug': 'example',
                                               'workspace': 'example'})
        # Records that arrived with caller ids (a UUID, as an import leaves them): one in Global and two in a project,
        # written as the store holds them, the newest change first inside each group.
        self.global_record, self.child, self.parent = (str(uuid4()) for _ in range(3))
        with self.db.transaction() as uow:
            for project_id, identity, title, parent_id, stamp in (
                    (None, self.global_record, 'Global record', None, '2026-11-13T10:00:00.000000Z'),
                    (self.project, self.parent, 'Parent record', None, '2026-11-11T10:00:00.000000Z'),
                    (self.project, self.child, 'Child record', self.parent, '2026-11-12T10:00:00.000000Z')):
                uow.connection.execute(
                    "INSERT INTO tasks(project_id,id,title,status,created_by,created_at,updated_at,parent_id,fields_json) "
                    "VALUES(?,?,?,'open',?,?,?,?,?)",
                    (project_id, identity, title, self.lead, fixture.STAMP, stamp, parent_id,
                     '{"$task": {"task_type": "task", "record_type": "content"}}'))
        # A registered global agent reads the one project it may reach; the record list itself is a global read.
        self.client = transport(self.db, self.registry, self.app,
                                replace(self.ctx(self.lead), allowed_project_ids=frozenset({self.project})))
        self.actor = NS(principal=NS(id=self.lead, kind='agent'))

    def listed(self, **arguments):
        return self.call('tasks_records_list', {'record_types': ['content'], **arguments})

    def records(self, result):
        """Every record a page shows, in the answer's order."""
        self.assertNotIn('error', result, result)
        return [record for group in result['data']['groups'] for record in group['records']]

    def public(self):
        return self.names([('task', self.global_record), ('task', self.child), ('task', self.parent),
                           ('record', self.project)])

    def test_the_record_list_names_every_record_and_project_as_the_task_reads_do(self):
        result = self.listed()

        public = self.public()
        self.assert_public_only(result, [self.global_record, self.child, self.parent, self.project],
                                shown=[public[self.global_record], public[self.child], public[self.parent],
                                       public[self.project]])
        self.assertEqual([(group['project_id'], group['name']) for group in result['data']['groups']],
                         [(None, 'Global'), (public[self.project], 'Example')])
        shown = {record['title']: record for record in self.records(result)}
        self.assertEqual((shown['Child record']['id'], shown['Child record']['parent_id']),
                         (public[self.child], public[self.parent]))
        self.assertEqual(shown['Global record']['id'], public[self.global_record])
        # The same records, read by their own tools, carry exactly these names: one name per record on every surface.
        one = self.call('tasks_get', {'scope': 'project', 'project_id': public[self.project], 'task_id': self.child})
        index = self.call('tasks_list', {'scope': 'project', 'project_id': public[self.project]})
        tasks = {task['title']: task for task in index['data']['tasks']}
        self.assertEqual((one['data']['task']['id'], one['data']['task']['parent']['id'], one['data']['task']['project_id']),
                         (public[self.child], public[self.parent], public[self.project]))
        self.assertEqual((tasks['Child record']['id'], tasks['Child record']['project_id']),
                         (public[self.child], public[self.project]))

    def test_a_record_the_list_shows_is_taken_back_by_the_task_read(self):
        public = self.public()
        shown = {record['title']: record for record in self.records(self.listed())}

        back = self.accepted_back('tasks_get', {'scope': 'project', 'project_id': public[self.project]},
                                  'task_id', shown['Child record']['id'])

        self.assertEqual((back['data']['task']['id'], back['data']['task']['parent']['id']),
                         (public[self.child], public[self.parent]))

    def test_the_record_list_cursor_continues_and_every_page_is_named_publicly(self):
        seen, cursor, pages = [], None, 0
        while pages < 5:
            result = self.listed(limit=1, **({'cursor': cursor} if cursor else {}))

            self.assert_public_only(result, [self.global_record, self.child, self.parent, self.project])
            seen += [record['id'] for record in self.records(result)]
            pages += 1
            cursor = result['data'].get('cursor')
            if not cursor:
                break
        public = self.public()
        self.assertEqual((seen, pages), ([public[self.global_record], public[self.child], public[self.parent]], 3))


class MessageSurfaceTests(TransportCase, unittest.TestCase):
    """The Signoff, inbox, message and agent-profile reads on the private-thread instance."""

    def setUp(self):
        signoff_fixture.SignoffSourceTests.setUp(self)
        # The fixture's own registry is frozen; it is reopened so the inbox and the agent tools can join it.
        registry = OperationRegistry(self.registry.entries())
        for descriptor in self.registry.installed():
            registry.register(descriptor)
        self.app.registry = self.registry = registry
        host = NS(read_special=lambda *args: None, project_special=lambda *args: None)
        related = RelatedResources(self.app, NS(), host=host, read_operations=READ_OPERATIONS)
        self.inbox = InboxService(self.app, NS(related=related)).register()
        AgentOperations(NS(registry=registry)).register(registry)
        registry.freeze()
        self.contexts = {self.ctx.principal_id: self.ctx}
        self.policy.context_for = self.context
        self.coordinator = self.agent('ordubashy')
        self.client = transport(self.db, self.registry, self.app, self.coordinator)
        self.actor = NS(principal=NS(id=self.coordinator.principal_id, kind='agent'))

    def context(self, principal_id, project_id=None, review_project_id=None, **_):
        found = self.contexts.get(principal_id, self.ctx)
        return replace(found, project_id=project_id, review_project_id=review_project_id)

    def agent(self, role):
        """An agent of this fixture: its principal, its profile, and the context it calls with."""
        identity = new_id()
        profile = {'schema_version': 2, 'agent_id': identity, 'profile_revision': 1, 'name': role,
                   'display_name': role.title(), 'status': 'active', 'runtime': 'claude-code',
                   'role': {'id': role, 'version': '1.0.0', 'digest': 'sha256:' + '0' * 64},
                   'scope': {'kind': 'ecosystem', 'global_capabilities': ['read_global_context']},
                   'assignment_brief': 'Do the work.', 'plugins': [], 'tool_policy': {'overrides': {}},
                   'presentation': {}, 'created_at': '2026-11-10T12:00:00.000000Z'}
        with self.db.transaction() as uow:
            uow.repository('principals').insert({'id': identity, 'kind': 'agent', 'display_name': role})
            uow.repository('agent_profiles', project_id=None).insert({'agent_id': identity, 'principal_id': identity,
                'name': role, 'workspace': role, 'status': 'active', 'profile_json': profile})
        context = replace(self.ctx, principal=Principal(identity, 'agent'), source='mcp', profile_revision=1)
        self.contexts[identity] = context
        return context

    def posted(self):
        """An acknowledge report the coordinator posted on the fixture's own Global Task, as the store holds it."""
        created = self.call('signoffs_input_create', {'scope': 'global', 'idempotency_key': new_id(), 'request_key': 'daily',
            'form': {'title': 'Daily report, 12 Nov', 'explanation': 'What the day held.', 'kind': 'acknowledge',
                     'selection_mode': 'none', 'notes_required': False},
            'report_task': {'id': 'work', 'project_id': None}})
        self.assertEqual((created['status'], created.get('error')), ('ok', None), created)
        return self.stored("SELECT id FROM signoffs ORDER BY created_at DESC, id DESC")[0][0]

    def responded(self, signoff):
        """The owner's answer to the report, so the coordinator's inbox holds an event for it."""
        with self.db.read() as uow:
            row = uow.connection.execute("SELECT proposal_revision, payload_hash, status_revision FROM signoffs WHERE id=?",
                                         (signoff,)).fetchone()
        result = self.signoffs.respond(self.ctx, signoff, proposal_revision=row["proposal_revision"],
                                       payload_hash=row["payload_hash"], expected_status_revision=row["status_revision"],
                                       idempotency_key=new_id(), notes='Looks fine; chase Linden tomorrow.')
        self.assertEqual(result.status, 'ok', result.error)

    def test_signoff_reads_show_public_ids_only(self):
        signoff = self.posted()

        listed = self.call('signoffs_list', {'scope': 'global'})
        one = self.call('signoffs_get', {'scope': 'global', 'signoff_id': signoff})

        public = self.names([('record', signoff), ('record', self.coordinator.principal_id)])
        self.assert_public_only(listed, [signoff, self.coordinator.principal_id], shown=[public[signoff]])
        self.assert_public_only(one, [signoff, self.coordinator.principal_id], shown=[public[signoff]])

    def test_the_inbox_shows_public_ids_only(self):
        signoff = self.posted()
        self.responded(signoff)

        inbox = self.call('inbox_list', {'scope': 'global'})

        submission, = self.stored('SELECT id FROM signoff_submissions WHERE signoff_id=?', signoff)[0]
        public = self.names([('record', identity) for identity in (signoff, self.coordinator.principal_id, submission)])
        self.assert_public_only(inbox, [signoff, self.coordinator.principal_id, submission],
                                shown=[public[signoff], public[submission]])
        item = next(row for row in inbox['data']['items'] if row['source_id'] == public[signoff])
        self.assertEqual(item['submission_id'], public[submission])
        self.assertEqual(item['submission_status'], 'pending')
        self.assertTrue(item['has_owner_note'])
        reply = self.accepted_back('signoffs_get', {'scope': 'global', 'signoff_id': item['source_id']},
                                   'submission_id', item['submission_id'])
        self.assertEqual(reply['data']['submission']['id'], item['submission_id'])

    def test_the_message_list_shows_public_ids_only(self):
        peer = self.agent('session')
        sent_message = self.call('agents_message_send', {'scope': 'global', 'idempotency_key': new_id(),
                                                         'to_agent_id': peer.principal_id,
                                                         'summary': 'The date', 'message': 'Friday the 13th.'})
        self.assertEqual((sent_message['status'], sent_message.get('error')), ('ok', None), sent_message)
        message = self.stored('SELECT id, thread_id FROM agent_messages')[0]

        recipient = NS(principal=NS(id=peer.principal_id, kind='agent'))
        messages = asyncio.run(self.client._single_result('agents_messages_list', {'scope': 'global'}, recipient))

        internal = [message[0], message[1], self.coordinator.principal_id, peer.principal_id]
        public = self.names([('record', identity) for identity in internal])
        self.assert_public_only(messages, internal, shown=[public[message[0]], public[message[1]]])

    def test_the_agent_profile_read_show_public_ids_only(self):
        result = self.call('agents_get', {'agent_id': self.coordinator.principal_id})

        public = self.names([('record', self.coordinator.principal_id)])
        self.assert_public_only(result, [self.coordinator.principal_id], shown=[public[self.coordinator.principal_id]])

    def test_a_public_id_an_agent_is_shown_is_accepted_back_by_the_tool(self):
        signoff = self.posted()
        shown = self.call('signoffs_get', {'scope': 'global', 'signoff_id': signoff})['data']['signoff']['id']

        back = self.accepted_back('signoffs_get', {'scope': 'global'}, 'signoff_id', shown)

        self.assertEqual(back['data']['signoff']['id'], shown)


class OpeningTests(handoff_fixture.HandoffCase, TransportCase):
    """The compaction opening: the text a fresh conversation starts from names Tasks publicly and owner messages by the id
    they are read by."""

    def setUp(self):
        super().setUp()
        # A Task that arrived with a caller's own id, named by the handoff the opening is composed from.
        self.legacy = str(uuid4())
        with self.db.transaction() as uow:
            uow.connection.execute(
                "INSERT INTO tasks(project_id,id,title,status,created_by,created_at,updated_at) VALUES(NULL,?,?,?,?,?,?)",
                (self.legacy, 'Imported work', 'open', self.lead, fixture.STAMP, fixture.STAMP))

    session = staticmethod(owner_inputs_fixture.OwnerInputsTests.session)

    def message(self, text, minutes):
        """One owner message with a real owner-message id, as the host's own message store issues it."""
        identity = str(uuid4())
        self.said.append({'id': identity, 'at': handoff_fixture.at(minutes), 'channel': 'chat', 'place': None,
                          'text': text, 'redacted': False})
        return identity

    def test_the_opening_names_the_tasks_it_points_at_by_their_public_ids(self):
        self.message('Please pay the creators.', 5)
        handle = self.form()[0]['id']
        self.filed([{'id': handle, 'status': 'done', 'note': 'Paid in full.', 'task_id': self.legacy}])

        text = self.opening()['text']

        public = self.names([('task', self.legacy)])
        self.assertIn(f'"Imported work" ({public[self.legacy]})', text)
        self.assertNotIn(self.legacy, text)

    def stored_messages(self, text):
        """One chat turn and one private Task thread message of the owner's, kept as the message store keeps them, under
        the ids ``conversation_history_search`` returns."""
        self.archives, self.runtime = {}, NS(database=self.db)
        archive = lambda profile: self.archives[profile['agent_id']]
        runtime = NS(application=self.app, database=self.db, registry=self.registry,
                     native_chat=NS(indexer=NS(archive=archive)))
        OwnerInputs(runtime, clock=lambda: self.now).register()
        # The thread's source is authorized by the real read of its Task; only its label is the Focus board's projection.
        runtime.private_conversations = PrivateConversations(NS(app=self.app, domains=NS(tasks=self.tasks)))
        self.app.attention = NS(legacy=NS(resolve=lambda ctx, found, uow: {**found, 'label': 'Pay creators'}))
        chat, _ = owner_inputs_fixture.OwnerInputsTests.turn(self, self.lead, text, handoff_fixture.at(5))
        conversation, message, written = new_id(), new_id(), handoff_fixture.at(6)
        with self.db.transaction() as uow:
            uow.connection.execute(
                "INSERT INTO owner_conversations(id,source_key,source_type,source_id,audience,created_at,updated_at) "
                "VALUES(?,?,'task',?,'owner_ordubashy',?,?)",
                (conversation, source_key('task', None, self.pay), self.pay, written, written))
            uow.connection.execute(
                "INSERT INTO owner_conversation_messages(id,conversation_id,created_by,author_role,body,created_at) "
                "VALUES(?,?,?,'owner',?,?)", (message, conversation, self.owner, text, written))
        thread = 'thread:' + message
        for identity, channel, minutes in ((chat, 'chat', 5), (thread, 'thread', 6)):
            self.said.append({'id': identity, 'at': handoff_fixture.at(minutes), 'channel': channel, 'place': None,
                              'text': text, 'redacted': False})
        return chat, thread

    def test_a_cut_owner_message_names_the_id_the_whole_text_is_read_by(self):
        long = ('A long letter from the owner. ' * 200).strip()
        stored = self.stored_messages(long)
        self.filed([{'id': entry['id'], 'status': 'remaining', 'note': 'Not done. Honorary.', 'task_id': self.legacy}
                    for entry in self.form()])

        text = self.opening()['text']

        printed = re.findall(r'conversation_history_get ([^\]]+)\]', text)
        self.assertEqual(printed, list(stored))
        self.client = transport(self.db, self.registry, self.app, self.ctx(self.lead))
        self.actor = NS(principal=NS(id=self.lead, kind='agent'))
        for identity in printed:
            with self.subTest(identity=identity.split(':')[0]):
                back = self.call('conversation_history_get', {'scope': 'global', 'id': identity})
                self.assertEqual((back['status'], back.get('error')), ('ok', None), back)
                self.assertEqual(back['data']['item']['text'], long)

if __name__ == '__main__':
    unittest.main()