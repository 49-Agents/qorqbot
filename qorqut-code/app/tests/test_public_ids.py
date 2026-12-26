"""One pool of six-character public names: drawn at random, never reused, and resolved back to the record it names."""
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace as NS
import unittest
from unittest import mock
from uuid import uuid4

from qorqut.composition.assembly import host_assembly
from qorqut.composition.public_ids import names
from qorqut.service.changes import ChangeFeed
from qorqut.storage import public_ids as fill
from qorqut_operations.contracts import DomainError
from qorqut_operations.records import public_ids
from qorqut_operations.storage.database import Database

STAMP = '2026-11-10T12:00:00Z'
LEGACY_UUID = str(uuid4())


class PublicIdTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.db = Database(Path(temporary.name) / 'operations.sqlite3',
                           assembly=host_assembly(ChangeFeed())).initialize_target()
        self.addCleanup(self.db.close)
        self.owner, self.project = str(uuid4()), str(uuid4())
        with self.db.transaction() as uow:
            uow.repository('principals').insert(dict(id=self.owner, kind='human', display_name='Owner', active=1,
                                                     created_at=STAMP, updated_at=STAMP))
            uow.repository('projects').insert({'id': self.project, 'name': 'Project', 'slug': 'project',
                                               'workspace': 'project'})

    def write(self, statement, parameters=()):
        with self.db.transaction() as uow:
            uow.connection.execute(statement, parameters)

    def rows(self):
        with self.db.read() as uow:
            return [tuple(row) for row in uow.connection.execute('SELECT id,kind,target FROM public_ids ORDER BY id')]

    def task(self, identity, project=None):
        self.write("INSERT INTO tasks(project_id,id,title,status,created_by,created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
                   (project, identity, 'Legacy ' + identity, 'open', self.owner, STAMP, STAMP))

    def test_a_public_id_is_six_unambiguous_characters_and_compares_without_case(self):
        self.assertEqual(public_ids.LENGTH, 6)
        self.assertEqual(public_ids.ALPHABET, '23456789abcdefghjkmnpqrstuvwxyz')
        self.assertEqual(len(set(public_ids.ALPHABET)), 31)
        self.assertFalse(set('01ilo') & set(public_ids.ALPHABET))
        for _ in range(500):
            candidate = public_ids.generate()
            self.assertEqual(len(candidate), 6)
            self.assertTrue(set(candidate) <= set(public_ids.ALPHABET), candidate)
        # Six characters are a public id; five are a legacy Task id, which is not one (the table keeps accepting them
        # for a store that registered a record before this pool existed).
        for value, fits in (('abcdef', True), ('ABCDEF', True), ('abcde', False), ('abcd', False), ('abcdefg', False),
                            ('abcde0', False), ('abcdei', False), ('', False), (None, False), (7, False)):
            self.assertEqual(public_ids.is_public(value), fits, value)
        with self.db.transaction() as uow:
            public_ids.register(uow.connection, 'signoff', str(uuid4()), 'abcdef')
        # A row may not come back in another case: one id names one record.
        with self.assertRaises(DomainError) as refusal:
            self.write("INSERT INTO public_ids(id,kind,target,created_at) VALUES('ABCDEF','signoff',?,'now')",
                       (str(uuid4()),))
        self.assertEqual(refusal.exception.code, 'revision_conflict')
        self.assertEqual(len(self.rows()), 1)

    def test_a_taken_id_is_drawn_again_and_a_hopeless_source_is_refused(self):
        with self.db.transaction() as uow:
            public_ids.register(uow.connection, 'signoff', str(uuid4()), 'abcdef')
        # A Task id in another scope and an id a relocation recorded are taken too, in either case.
        self.task('vwxyzk')
        self.write("INSERT INTO task_moves(move_id,task_id,source_project_id,destination_project_id,task_created_at,"
                   "revision_before,revision_after,actor_id,moved_at) VALUES(?,?,NULL,?,?,1,2,?,?)",
                   (str(uuid4()), 'm2k7pq', self.project, STAMP, self.owner, STAMP))
        with self.db.read() as uow:
            for identity in ('abcdef', 'ABCDEF', 'vwxyzk', 'M2K7PQ'):
                self.assertTrue(public_ids.taken(uow.connection, identity), identity)
            self.assertFalse(public_ids.taken(uow.connection, 'stuvwx'))
        draws = iter(['abcdef', 'vwxyzk', 'm2k7pq', 'stuvwx'])
        with mock.patch.object(public_ids, 'generate', side_effect=lambda: next(draws)):
            with self.db.transaction() as uow:
                self.assertEqual(public_ids.allocate(uow.connection), 'stuvwx')
        # A source that only repeats a taken id ends with a clear, retryable refusal instead of a loop.
        with mock.patch.object(public_ids, 'generate', return_value='abcdef') as generate:
            with self.db.transaction() as uow:
                with self.assertRaises(DomainError) as refusal:
                    public_ids.allocate(uow.connection)
        self.assertEqual((refusal.exception.code, refusal.exception.retryable), ('operation_unavailable', True))
        self.assertEqual(generate.call_count, public_ids.ATTEMPTS)
        # An allocation redraws the same way, so no record is named with an id another record has.
        with mock.patch.object(public_ids, 'generate', side_effect=['abcdef', 'vwxyzk', 'stuvwx']) as generate:
            with self.db.transaction() as uow:
                self.assertEqual(public_ids.public_id(uow.connection, 'signoff', str(uuid4())), 'stuvwx')
        self.assertEqual(generate.call_count, 3)

    def test_a_taken_lookup_searches_an_index_for_every_place_it_asks(self):
        # The fill asks taken() once per id it draws; a scan of every Task and every move per draw is minutes of work on a
        # real store, so each part of the question must search an index.
        statement = " UNION ALL ".join(public_ids.TAKEN) + " LIMIT 1"
        with self.db.read() as uow:
            plan = [row[3] for row in uow.connection.execute("EXPLAIN QUERY PLAN " + statement, ('abcdef',) * 3)]
        # The compound's own rows say nothing about work done; one access row per lookup does.
        lookups = [step for step in plan if step.startswith(('SEARCH', 'SCAN'))]
        self.assertEqual(len(lookups), len(public_ids.TAKEN), plan)
        for step in lookups:
            self.assertTrue(step.startswith('SEARCH'), step)
        for index in ('public_ids', 'tasks_id_nocase', 'task_moves_task_id_nocase'):
            self.assertTrue(any(index in step for step in lookups), (index, plan))

    def test_a_registry_row_is_never_edited_or_deleted(self):
        target = str(uuid4())
        with self.db.transaction() as uow:
            public_ids.register(uow.connection, 'signoff', target, 'abcdef')
        for statement, parameters in (("UPDATE public_ids SET kind='task' WHERE id='abcdef'", ()),
                                      ("UPDATE public_ids SET id='ghjkmn' WHERE id='abcdef'", ()),
                                      ("UPDATE public_ids SET target=? WHERE id='abcdef'", (str(uuid4()),)),
                                      ("DELETE FROM public_ids WHERE id='abcdef'", ())):
            with self.assertRaises(DomainError) as refusal:
                self.write(statement, parameters)
            self.assertEqual(refusal.exception.code, 'validation_error', statement)
        self.assertEqual(self.rows(), [('abcdef', 'signoff', target)])

    def test_a_record_keeps_one_public_id(self):
        target = str(uuid4())
        with self.db.transaction() as uow:
            first = public_ids.public_id(uow.connection, 'signoff', target)
        with self.db.transaction() as uow:
            self.assertEqual(public_ids.public_id(uow.connection, 'signoff', target), first)
        self.assertEqual(self.rows(), [(first, 'signoff', target)])
        # Another kind is another record: the same internal id is named once per kind.
        with self.db.transaction() as uow:
            other = public_ids.public_id(uow.connection, 'timeline_entry', target)
        self.assertNotEqual(other, first)
        self.assertEqual(len(self.rows()), 2)

    def test_the_startup_fill_names_every_record_once_and_a_second_run_changes_nothing(self):
        # Legacy Task ids of every shape, and one Task created since the pool existed: its key is already its public id.
        for identity in ('abcde', LEGACY_UUID, 'seo-autopilot', 'stuvwx'):
            self.task(identity)
        with self.db.transaction() as uow:
            public_ids.register(uow.connection, 'task', 'stuvwx', 'stuvwx')
        self.write("INSERT INTO timeline_entries(id,item_type,item_id,sequence,action,kind,text,created_by,created_at) "
                   "VALUES('012a34bc','task','abcde',1,'add','fact','Filed',?,'now')", (self.owner,))
        self.write("INSERT INTO timeline_questions(id,item_type,item_id,text,blocking,raised_by,sequence,created_by,"
                   "created_at) VALUES('1234abcd','task','abcde','Which?',0,'coordinator',1,?,'now')", (self.owner,))
        # Nothing a dashboard or an internal job owns is named: the Context stores, counters, receipts, jobs and runs.
        named = {table for _, tables in fill.KINDS for table, _ in tables}
        self.assertEqual(named & {'jobs', 'routine_runs', 'apply_receipts', 'idempotency_receipts', 'inbox_events',
                                  'focus_cards', 'native_sessions', 'session_registrations', 'attention_workflows'}, set())
        counts = fill.backfill(self.db)
        # The store's own seeded rows (the assembly's principals and profiles) are records too, so only what this test
        # added is counted exactly.
        self.assertEqual((counts['task'], counts['timeline']), (3, 2))
        self.assertGreaterEqual(counts['record'], 2)
        with self.db.read() as uow:
            # A Task created since the pool existed keeps its key; every other Task is drawn a new six-character id.
            self.assertEqual(public_ids.registered(uow.connection, 'stuvwx', 'task'), 'stuvwx')
            for legacy in ('abcde', LEGACY_UUID, 'seo-autopilot'):
                drawn = public_ids.registered(uow.connection, legacy, 'task')
                self.assertNotEqual(drawn, legacy)
                self.assertTrue(public_ids.is_public(drawn), (legacy, drawn))
                # The old id still names its Task, and the new one names the same Task.
                self.assertEqual(public_ids.resolve(uow.connection, legacy), ('task', legacy))
                self.assertEqual(public_ids.resolve(uow.connection, drawn), ('task', legacy))
            # Timeline entries and questions share the timeline kind, and every record row key is named as a record.
            for identity in ('012a34bc', '1234abcd'):
                self.assertTrue(public_ids.is_public(public_ids.registered(uow.connection, identity, 'timeline')))
            self.assertTrue(public_ids.is_public(public_ids.registered(uow.connection, self.owner, 'record')))
            self.assertTrue(public_ids.is_public(public_ids.registered(uow.connection, self.project, 'record')))
        before = self.rows()
        self.assertEqual(fill.backfill(self.db), {'task': 0, 'timeline': 0, 'record': 0})
        self.assertEqual(self.rows(), before)

    def test_public_for_names_a_record_once_and_a_stranger_once(self):
        target = str(uuid4())
        with self.db.transaction() as uow:
            drawn = public_ids.public_id(uow.connection, 'signoff', target)
        with self.db.transaction() as uow:
            self.assertEqual(public_ids.public_for(uow.connection, target), drawn)
            self.assertEqual(public_ids.public_for(uow.connection, target, kind_hint='signoff'), drawn)
            self.assertIsNone(public_ids.public_for(uow.connection, drawn))  # already public: nothing to translate
            # One record has one name whatever kind the caller asks about: a hint prefers its own kind's row and still
            # finds the record's name under another.
            self.assertEqual(public_ids.public_for(uow.connection, target, kind_hint='task'), drawn)
            # An internal id of another shape is named only under the kind that says so: a timeline entry is eight hex.
            entry = '012a34bc'
            self.assertIsNone(public_ids.public_for(uow.connection, entry))
            timeline_named = public_ids.public_for(uow.connection, entry, kind_hint='timeline')
            self.assertTrue(public_ids.is_public(timeline_named))
            # A UUID nothing names is named as a record on sight, and named only once.
            stranger = str(uuid4())
            lazy = public_ids.public_for(uow.connection, stranger)
            self.assertTrue(public_ids.is_public(lazy))
            self.assertEqual(public_ids.public_for(uow.connection, stranger), lazy)
            # The read-only lookups never draw: they answer for what a registry row already names, and nothing else.
            self.assertEqual(public_ids.registered(uow.connection, target, 'signoff'), drawn)
            self.assertIsNone(public_ids.registered(uow.connection, str(uuid4())))
            for other in ('seo-autopilot', 'abcdef0', '', None, 7):
                self.assertIsNone(public_ids.public_for(uow.connection, other), other)
        with self.db.read() as uow:
            self.assertEqual(public_ids.resolve(uow.connection, lazy), ('record', stranger))
            self.assertEqual(public_ids.resolve(uow.connection, timeline_named), ('timeline', entry))
        self.assertEqual(len(self.rows()), 3)

    def test_names_reads_all_records_in_one_query_and_answers_as_the_single_lookup_does(self):
        asked, older, receipted, unknown = (str(uuid4()) for _ in range(4))
        for identity, kind, target, at in (('aaaaaa', 'task', asked, '2026-01-01'), ('bbbbbb', 'record', asked, '2026-01-02'),
                                           ('cccccc', 'signoff', older, '2026-01-02'), ('dddddd', 'timeline', older, '2026-01-01'),
                                           ('eeeeee', 'receipt', receipted, '2026-01-01')):
            self.write('INSERT INTO public_ids(id,kind,target,created_at) VALUES(?,?,?,?)', (identity, kind, target, at))
        connection, statements = sqlite3.connect(self.db.path), []
        self.addCleanup(connection.close)
        connection.set_trace_callback(statements.append)
        unit = NS(connection=connection, writable=False, database=None)  # reads only, so nothing is drawn
        found = names(unit, [('record', identity) for identity in (asked, older, receipted, unknown, asked)])
        self.assertEqual(len(statements), 1, statements)
        # The asked kind's name; without one the oldest; a receipt's name is never the record's.
        self.assertEqual(found, {asked: 'bbbbbb', older: 'dddddd'})
        self.assertEqual(found, {identity: name for identity in (asked, older, receipted, unknown)
                                 if (name := public_ids.registered(connection, identity, 'record'))})

    def test_resolve_takes_a_public_id_first_then_a_task_id_then_an_internal_id(self):
        # Stored Task ids are mixed: five characters, UUIDs, slugs and imported caller ids. Each names its Task, as stored.
        legacy = ('abcde', LEGACY_UUID, 'seo-autopilot', 'imported-caller-id')
        for identity in legacy:
            self.task(identity)
        with self.db.read() as uow:
            for identity in legacy:
                self.assertEqual(public_ids.resolve(uow.connection, identity), ('task', identity))
            self.assertEqual(public_ids.resolve(uow.connection, 'ABCDE'), ('task', 'abcde'))
            self.assertEqual(public_ids.resolve(uow.connection, LEGACY_UUID.upper()), ('task', LEGACY_UUID))
        # A registered public id always wins, even where a Task has the same five characters (the allocator refuses to make
        # such a pair, but a store may carry one that arrived another way).
        signoff = str(uuid4())
        self.write("INSERT INTO public_ids(id,kind,target,created_at) VALUES('abcde','signoff',?,'now')", (signoff,))
        target = str(uuid4())
        with self.db.transaction() as uow:
            drawn = public_ids.public_id(uow.connection, 'signoff', target)
        with self.db.read() as uow:
            self.assertEqual(public_ids.resolve(uow.connection, 'abcde'), ('signoff', signoff))
            # A full internal id finds the record registered under it.
            self.assertEqual(public_ids.resolve(uow.connection, target), ('signoff', target))
            for unknown in ('fghjkm', 'nobody-at-all', '', None, 7):
                self.assertIsNone(public_ids.resolve(uow.connection, unknown), unknown)
        self.assertEqual((len(drawn), len(self.rows())), (public_ids.LENGTH, 2))

    def test_startup_fill_skips_retired_attention_workflows_and_keeps_existing_mappings(self):
        agent = str(uuid4())
        with self.db.transaction() as uow:
            uow.repository('principals').insert(dict(id=agent, kind='agent', display_name='Ordubashy', active=1,
                                                     created_at=STAMP, updated_at=STAMP))
            uow.repository('agent_profiles', project_id=None).insert(
                dict(agent_id=agent, principal_id=agent, name='ordubashy', workspace='/tmp/ordubashy',
                     status='active', profile_json={'status': 'active', 'role': {'id': 'ordubashy'},
                                                    'scope': {'kind': 'ecosystem'}},
                     created_at=STAMP, updated_at=STAMP))
            public_ids.register(uow.connection, 'record', 'kept-run', 'kept23')
            for run_id in ('retired-run', 'kept-run'):
                uow.connection.execute(
                    'INSERT INTO attention_workflows(agent_id,run_id,consumer_id,work_task_json,workflow_ref,'
                    'workflow_name,updated_at) VALUES(?,?,?,?,?,?,?)',
                    (agent, run_id, 'session', '{"type":"task","id":"work","project_id":null}', 'ref', 'Example', STAMP))
        fill.backfill(self.db)
        with self.db.read() as uow:
            self.assertIsNone(public_ids.registered(uow.connection, 'retired-run'))
            self.assertEqual(public_ids.registered(uow.connection, 'kept-run', 'record'), 'kept23')


if __name__ == '__main__':
    unittest.main()
