"""The retention drain reads the capture receipt before its commit unit, never inside it.

``overseer.retention_commit`` is a write unit. The gate's access decisions stay inside it exactly as they were and are
made on the same data; the receipt file they are compared against is read first, while no write unit is open.
"""
from contextlib import contextmanager
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from types import SimpleNamespace as NS
from unittest.mock import patch

from qorqut.composition.assembly import host_assembly
from qorqut.native_chat.projection import Entry, Lineage, SPEAKER_AGENT
from qorqut.overseer.retention_access import RetentionEventAccess
from qorqut.overseer.retention_drain import RetentionDrain
from qorqut.service.changes import ChangeFeed
from qorqut_operations.contracts import InvocationContext, Principal
from qorqut_operations.storage.database import Database

NOW = '2026-12-06T12:00:00.000000Z'
HOLDER = '11111111-1111-4111-8111-111111111111'
REGISTRATION = '22222222-2222-4222-8222-222222222222'
PROVIDER = 'claude'
CONVERSATION = 'conversation-1'
ARCHIVE = 'archive-1'
RECEIPT = 'receipt-1'
NATIVE_KEY = 'capture-1'
TASK_KEY = 'task-1'


class UnitSpy:
    """The real database, reporting how many of its write units are open while work runs."""

    def __init__(self, database):
        self.database = database
        self.open_writes = 0

    def __getattr__(self, name):
        return getattr(self.database, name)

    @contextmanager
    def transaction(self, **options):
        self.open_writes += 1
        try:
            with self.database.transaction(**options) as uow:
                yield uow
        finally:
            self.open_writes -= 1


class RecordingArchive:
    """The capture archive, replaced: for every receipt it loads it notes how many write units were open."""

    def __init__(self, receipt, database):
        self.receipt, self.database, self.reads = receipt, database, []

    def load_receipt(self, receipt_id):
        self.reads.append(self.database.open_writes)
        return self.receipt


class FakeReader:
    """The conversation reader, replaced: one page holding this case's records."""

    def __init__(self, entries):
        self.entries = entries

    def window(self, archive, receipt, provider, conversation_id, *, before=None, limit=50):
        return NS(entries=list(self.entries), older=None)


class FakeArchive:
    """The Overseer archive, replaced: one fixed material reference and no files."""

    def __init__(self, *arguments):
        pass

    def capture_retention(self, run_ref, records, refs, operation):
        return {'provider': 'overseer_archive', 'id': 'material-1', 'content_hash': 'digest'}


class RetentionDrainUnitTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.path = self.root / 'operations.sqlite3'
        self.db = Database(self.path, assembly=host_assembly(ChangeFeed())).initialize_target()
        self.addCleanup(self.db.close)
        self.database = UnitSpy(self.db)
        self.receipt = NS(agent_id=HOLDER, provider=PROVIDER, conversation_id=CONVERSATION, archive_id=ARCHIVE,
                          receipt_id=RECEIPT, record_boundary=100, record_sha256='sha')
        self.archive = RecordingArchive(self.receipt, self.database)
        self.lineage = Lineage(HOLDER, PROVIDER, CONVERSATION, ARCHIVE)
        self.entry = Entry(identity_kind='native', key='record-1', speaker=SPEAKER_AGENT, text='The plan is applied.',
                           offset=1, length=5, timestamp=NOW, references=(('delta', 'delta-1', None),))
        self.runtime = NS(
            database=self.database,
            application=NS(ensure_writes_open=lambda _: None),
            paths=NS(overseer_archive=self.root / 'archive'),
            require_authority=lambda: None,
            native_chat=NS(indexer=NS(archive=lambda profile: self.archive)),
            policy=NS(context_for=self.context_for),
            agentic_layer=NS(overseer=NS(applications=NS(get=self.application))),
            domains=NS(tasks=NS(message_refs=lambda ctx, uow: [])))
        self.drain = RetentionDrain(self.runtime)
        self.drain.reader = FakeReader([self.entry])
        # Everything the gate reads from the installation's own configuration is replaced here; the receipt and the
        # event rows it resolves are the real ones.
        patch('qorqut.overseer.retention_access.active_role_holder', lambda connection, role: HOLDER).start()
        patch('qorqut.overseer.retention_access.current_agent_credential', lambda *args, **options: None).start()
        patch('qorqut.native_chat.store.active_profile',
              lambda *args, **options: {'agent_id': HOLDER, 'workspace': str(self.root / 'overseer')}).start()
        patch('qorqut.overseer.retention_access.Views',
              lambda layer: NS(get_admitted_run=lambda run_id: NS(run_id=run_id))).start()
        patch('qorqut.overseer.retention_access.owns_run', lambda uow, admission, holder, kind=None: True).start()
        patch('qorqut_operations.discussion.threads.message_view',
              lambda row, uow, refs: {'id': row['id'], 'created_at': row['created_at'],
                                     'body': row['body'], 'refs': []}).start()
        patch.object(RetentionEventAccess, 'authorize_source', lambda gate, ref: None).start()
        patch.object(RetentionEventAccess, 'authorize_retention', lambda gate, run_ref, *, action: None).start()
        patch('qorqut.overseer.retention_drain.PrivateArchive', FakeArchive).start()
        self.addCleanup(patch.stopall)
        self.fixture()

    def context_for(self, principal_id, *, project_id=None, review_project_id=None, uow=None, source=None):
        return InvocationContext(Principal(principal_id, 'agent'), project_id=project_id, request_id='request-1',
                                 global_capabilities=frozenset({'manage_agentic_layer'}))

    def application(self, application_id, *, plan_revision):
        return {'id': application_id, 'run_id': 'run-1', 'delta_id': 'delta-1',
                'plan': {'delta_revision': 1, 'external_requirements': [{'id': 'requirement-1'}]}}

    def fixture(self):
        """One pending event of each kind, with the rows the gate resolves them against."""
        workspace = str(self.root / 'overseer')
        native = {'agent_id': HOLDER, 'provider': PROVIDER, 'conversation_id': CONVERSATION,
                  'receipt_id': RECEIPT, 'archive_id': ARCHIVE}
        task = {'request_key': 'request-1'}
        task_ref = {'provider': 'operations', 'kind': 'task', 'id': 'task-1',
                    'namespace': {'kind': 'global', 'project_id': None}}
        with self.db.transaction() as uow:
            connection = uow.connection
            connection.execute('INSERT INTO principals(id,kind,display_name,created_at,updated_at) VALUES(?,?,?,?,?)',
                               (HOLDER, 'agent', 'Overseer', NOW, NOW))
            connection.execute('INSERT INTO agent_profiles(agent_id,principal_id,name,workspace,status,profile_json,'
                               'created_at,updated_at) VALUES(?,?,?,?,?,?,?,?)',
                               (HOLDER, HOLDER, 'Overseer', workspace, 'active', '{}', NOW, NOW))
            connection.execute('INSERT INTO machine_registrations(id,principal_id,workspace,service_url,'
                               'profile_revision,created_at,updated_at) VALUES(?,?,?,?,?,?,?)',
                               (REGISTRATION, HOLDER, workspace, 'http://service.invalid', 1, NOW, NOW))
            connection.execute('INSERT INTO native_sessions(id,agent_id,provider,conversation_id,generation,transport,'
                               'process_pid,process_started,observed_at,verified_at) VALUES(?,?,?,?,?,?,?,?,?,?)',
                               ('session-1', HOLDER, PROVIDER, CONVERSATION, 1, 'managed', 1, NOW, NOW, NOW))
            connection.execute('INSERT INTO native_captures(agent_id,provider,conversation_id,transcript_path,'
                               'receipt_id,created_at,updated_at) VALUES(?,?,?,?,?,?,?)',
                               (HOLDER, PROVIDER, CONVERSATION, '/overseer/transcript.jsonl', RECEIPT, NOW, NOW))
            for key, kind, source in ((NATIVE_KEY, 'native_capture', native), (TASK_KEY, 'task', task)):
                connection.execute('INSERT INTO overseer_retention_events(event_key,kind,source_json,state,updated_at)'
                                   ' VALUES(?,?,?,?,?)', (key, kind, json.dumps(source), 'pending', NOW))
            connection.execute('INSERT INTO overseer_development_tasks(request_key,application_id,plan_revision,'
                               'requirement_id,task_id,task_ref_json) VALUES(?,?,?,?,?,?)',
                               ('request-1', 'app-1', 1, 'requirement-1', 'task-1', json.dumps(task_ref)))
            connection.execute('INSERT INTO overseer_development_task_links(request_key,operation_id,linked_at)'
                               ' VALUES(?,?,?)', ('request-1', 'operation-1', NOW))
            connection.execute('INSERT INTO tasks(project_id,id,title,status,created_by,created_at,updated_at)'
                               ' VALUES(NULL,?,?,?,?,?,?)',
                               ('task-1', 'The filed requirement', 'open', HOLDER, NOW, NOW))
            connection.execute('INSERT INTO thread_messages(project_id,id,item_type,item_id,body,author_id,'
                               'recorder_id,created_at) VALUES(NULL,?,?,?,?,?,?,?)',
                               ('message-1', 'task', 'task-1', 'The requirement is filed.', HOLDER, HOLDER, NOW))

    def raw(self):
        connection = sqlite3.connect(self.path, timeout=5, isolation_level=None)
        self.addCleanup(connection.close)
        connection.row_factory = sqlite3.Row
        return connection

    def committed(self, key):
        """The rows this event's commit unit left, without the times it wrote them or the digests it derives keys from."""
        connection = self.raw()
        return {
            'events': [dict(row) for row in connection.execute(
                'SELECT event_key,kind,state,cursor_json,gap_code FROM overseer_retention_events WHERE event_key=?',
                (key,))],
            'materials': [dict(row) for row in connection.execute(
                'SELECT event_key,material_ref_json,record_json,targets_json,occurred_at'
                ' FROM overseer_retained_materials WHERE event_key=?', (key,))],
            'links': [dict(row) for row in connection.execute(
                'SELECT entry_id,target_kind,target_id,occurred_at FROM overseer_retained_links'
                ' WHERE material_key IN (SELECT material_key FROM overseer_retained_materials WHERE event_key=?)'
                ' ORDER BY entry_id,target_kind,target_id', (key,))],
        }

    def state(self, key):
        return self.raw().execute('SELECT state FROM overseer_retention_events WHERE event_key=?', (key,)).fetchone()[0]

    def resolved(self, key, receipt):
        """What the gate resolves for one event: the old call when no receipt is passed, the new one when it is."""
        gate = RetentionEventAccess(self.runtime, key)
        with self.database.read() as uow:
            if receipt is None:
                event, source, binding, ctx, session = gate._resolve(uow)
            else:
                event, source, binding, ctx, session = gate._resolve(uow, receipt=receipt)
        return [dict(event), source, binding, ctx, session]

    # ----- where the receipt is read ------------------------------------------------------------------------------------

    def test_the_receipt_is_never_read_inside_a_write_unit(self):
        self.drain._event(NATIVE_KEY)
        self.assertTrue(self.archive.reads)                  # the receipt was read at all
        self.assertEqual(set(self.archive.reads), {0})       # and never while a write unit was open
        self.assertEqual(self.state(NATIVE_KEY), 'complete')

    # ----- what the commit leaves ---------------------------------------------------------------------------------------

    def test_native_capture_commits_the_same_rows(self):
        self.drain._event(NATIVE_KEY)
        self.assertEqual(self.committed(NATIVE_KEY), {
            'events': [{'event_key': NATIVE_KEY, 'kind': 'native_capture', 'state': 'complete',
                        'cursor_json': '{"before":null}', 'gap_code': None}],
            'materials': [{'event_key': NATIVE_KEY,
                           'material_ref_json': '{"content_hash":"digest","id":"material-1","provider":"overseer_archive"}',
                           'record_json': '{"count":1,"kind":"native_capture"}',
                           'targets_json': '[{"id":"delta-1","project_id":null,"type":"delta"}]',
                           'occurred_at': None}],
            'links': [{'entry_id': self.lineage.entry_id('native', 'record-1'), 'target_kind': 'delta',
                       'target_id': 'delta-1', 'occurred_at': NOW}]})

    def test_task_commits_the_same_rows(self):
        self.drain._event(TASK_KEY)
        self.assertEqual(self.committed(TASK_KEY), {
            'events': [{'event_key': TASK_KEY, 'kind': 'task', 'state': 'pending',
                        'cursor_json': '{"after":["' + NOW + '","message-1"]}', 'gap_code': None}],
            'materials': [{'event_key': TASK_KEY,
                           'material_ref_json': '{"content_hash":"digest","id":"material-1","provider":"overseer_archive"}',
                           'record_json': '{"count":1,"kind":"task"}',
                           'targets_json': '[{"application_id":"app-1","batch_id":null,"delta_id":"delta-1",'
                                           '"delta_revision":1,"plan_revision":1}]',
                           'occurred_at': None}],
            'links': [{'entry_id': 'message-1', 'target_kind': 'application', 'target_id': 'app-1',
                       'occurred_at': NOW},
                      {'entry_id': 'message-1', 'target_kind': 'delta', 'target_id': 'delta-1',
                       'occurred_at': NOW}]})

    # ----- the gate's decisions -----------------------------------------------------------------------------------------

    def test_the_gate_decides_on_the_same_data_from_the_receipt_read_before_the_unit(self):
        for key in (NATIVE_KEY, TASK_KEY):
            with self.subTest(key=key):
                self.assertEqual(self.resolved(key, None), self.resolved(key, self.receipt))


if __name__ == '__main__':
    unittest.main()