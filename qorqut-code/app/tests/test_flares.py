"""Flares, their access, Trace and upgrade."""
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
import sqlite3
from unittest.mock import patch

from qorqut.experience.flares import Flares
from qorqut.trace import store
from qorqut_operations.contracts import new_id, plain
from qorqut_operations.records import public_ids
from test_experience import ExperienceCase


class FlaresTests(ExperienceCase):
    def setUp(self):
        super().setUp()
        self.runtime.paths.instance_root = Path(self.runtime.database.path).parent
        with self.runtime.database.transaction() as uow:
            uow.connection.execute("INSERT INTO projects(id,slug,workspace,name,created_at,updated_at) "
                                   "VALUES('project','project','/project','Project','now','now')")

    def raise_(self, args=None, ctx=None):
        return self.ok('flare_raise', args, ctx=ctx or self.runtime.worker)

    def test_raise_items_and_validation(self):
        first = self.raise_()
        self.assertEqual(first['flare']['items'], [])
        found = self.raise_({'items': [{'kind': 'project', 'id': 'missing'}]})
        self.assertEqual(found['dropped'][0]['id'], 'missing')
        with self.runtime.database.read() as uow:
            project = uow.connection.execute('SELECT id FROM projects LIMIT 1').fetchone()['id']
        result = self.raise_({'items': [{'kind': 'project', 'id': project}]})
        self.assertEqual(result['flare']['items'][0]['id'], project)
        for items in ('bad', [{'kind': 'bad', 'id': 'x'}], [{'kind': 'task', 'id': ' '}],
                      [{'kind': 'task', 'id': 'x'}] * 11):
            self.assertEqual(self.call('flare_raise', {'items': items}, ctx=self.runtime.worker).status, 'error')
        session = replace(self.runtime.worker, inbox_session_id='native-session')
        self.assertEqual(self.raise_(ctx=session)['flare']['conversation_id'], 'native-session')

    def test_raise_tags_a_message_schedule(self):
        identity = new_id()
        with self.runtime.database.transaction() as uow:
            uow.connection.execute(
                "INSERT INTO schedules(id,scope,name,created_by,created_at,updated_at,when_json,action_kind,action_ref_json,status) "
                "VALUES(?,'global','Morning note',?,'now','now','{}','message','{}','active')",
                (identity, self.runtime.worker.principal_id))
        result = self.raise_({'items': [{'kind': 'broadcast', 'id': identity}]})
        self.assertEqual((result['dropped'], result['flare']['items']),
                         ([], [{'kind': 'broadcast', 'id': identity, 'title': 'Morning note'}]))

    def test_raise_names_a_signoff_by_its_id_or_public_id(self):
        signoff = self.proposed()[2]['approval_request']['signoff_id']
        title = 'Delta proposal 1: Check the record before reporting work as done'
        expected = [{'kind': 'signoff', 'id': signoff, 'title': title}]
        by_id = self.raise_({'items': [{'kind': 'signoff', 'id': signoff}]})
        self.assertEqual((by_id['dropped'], by_id['flare']['items']), ([], expected))
        with self.runtime.database.transaction() as uow:
            public = public_ids.public_id(uow.connection, 'record', signoff)
        # Agents see the six-character name; either form, in any case, names the same Signoff once.
        both = self.raise_({'items': [{'kind': 'signoff', 'id': public.upper()}, {'kind': 'signoff', 'id': signoff}]})
        self.assertEqual((both['dropped'], both['flare']['items']), ([], expected))
        missing = self.raise_({'items': [{'kind': 'signoff', 'id': 'zzzzzz'}]})
        self.assertEqual(missing['dropped'], [{'kind': 'signoff', 'id': 'zzzzzz', 'reason': 'not found'}])

    def test_list_and_close(self):
        first = self.raise_()['flare']['id']
        self.now += timedelta(seconds=1)
        second = self.raise_(ctx=self.runtime.coordinator)['flare']['id']
        page = self.ok('flares_list', {'limit': 1})
        self.assertEqual((page['flares'][0]['id'], page['open_total'], page['next_cursor']), (first, 2, '1'))
        self.assertEqual(self.ok('flares_list', {'cursor': '1'})['flares'][0]['id'], second)
        self.assertEqual(self.ok('flares_list', {'agent': self.lead})['flares'][0]['id'], second)
        self.refused('flare_close', {'flare_id': first}, says='observation or a note')
        self.refused('flare_close', {'flare_id': first, 'observations': ['missing']}, says='No observation')
        closed = self.ok('flare_close', {'flare_id': first, 'note': 'Nothing to file.'})
        self.assertEqual((closed['state'], closed['note']), ('closed', 'Nothing to file.'))
        self.refused('flare_close', {'flare_id': first, 'note': 'again'}, code='invalid_transition')
        self.assertEqual([f['id'] for f in self.ok('flares_list', {'state': 'all'})['flares']], [second, first])
        self.assertEqual(self.ok('flares_list', {'state': 'closed'})['flares'][0]['id'], first)

    def test_close_links_and_run(self):
        identity = self.raise_()['flare']['id']
        run = self.start('extraction')
        filed = self.file(run, self.observation(new_cluster={'label': 'A problem'}))['observations'][0]['id']
        result = self.ok('flare_close', {'flare_id': identity, 'observations': [filed]})
        self.assertEqual(result['observations'], [filed])
        with self.runtime.database.read() as uow:
            self.assertEqual(uow.repository('flares').get(identity)['run_id'], run)

    def test_permissions(self):
        identity = self.raise_()['flare']['id']
        for op, args in [('flares_list', {}), ('flare_get', {'flare_id': identity}),
                         ('flare_close', {'flare_id': identity, 'note': 'none'})]:
            self.refused(op, args, ctx=self.runtime.worker, code='forbidden')
        for ctx in (self.runtime.coordinator, self.runtime.owner, self.applier):
            self.assertEqual(self.ok('flare_get', {'flare_id': identity}, ctx=ctx)['id'], identity)
            self.assertEqual(len(self.ok('flares_list', ctx=ctx)['flares']), 1)
        self.raise_(ctx=self.applier)

    def test_trace_empty_and_item_window(self):
        with self.runtime.database.read() as uow:
            project = uow.connection.execute('SELECT id FROM projects LIMIT 1').fetchone()['id']
        identity = self.raise_({'items': [{'kind': 'project', 'id': project}]})['flare']['id']
        empty = self.ok('flare_get', {'flare_id': identity})
        self.assertEqual((empty['before'], empty['items'][0]['events']), ([], []))
        conn = store.open_trace(self.runtime.paths.instance_root)
        self.addCleanup(conn.close)
        def event(at, name, refs=None):
            return {'source': 'test:' + name, 'producer': 'transcript', 'kind': 'tool_call',
                    'ts': at, 'agent_id': self.worker, 'actor': 'agent', 'summary': name, 'refs': refs or {}}
        store.upsert(conn, [event(self.now - timedelta(days=9), 'old', {'project_id': project}),
                            event(self.now - timedelta(days=7), 'cap', {'project_id': project}),
                            event(self.now - timedelta(days=2), 'item', {'project_id': project}),
                            event(self.now - timedelta(days=6), 'before'), event(self.now - timedelta(days=8), 'outside'),
                            {**event(self.now - timedelta(days=1), 'other-agent'), 'agent_id': self.lead}])
        queries, open_trace = [], store.open_trace
        def recorded(*args, **kwargs):
            connection = open_trace(*args, **kwargs)
            connection.set_trace_callback(queries.append)
            return connection
        with patch('qorqut.experience.flares.store.open_trace', side_effect=recorded):
            got = self.ok('flare_get', {'flare_id': identity})
        event_queries = [sql for sql in queries if 'FROM events e' in sql]
        self.assertTrue(event_queries)
        self.assertTrue(all('e.ts>=' in sql.replace(' ', '') and 'e.ts<=' in sql.replace(' ', '') for sql in event_queries))
        self.assertEqual(len(got['items'][0]['events']), 2)
        self.assertIn('item', got['items'][0]['events'][-1])
        self.assertTrue(any('before' in line for line in got['before']))
        self.assertFalse(any('outside' in line or 'other-agent' in line for line in got['before']))
        self.assertTrue(got['window_start'].startswith((self.now - timedelta(days=7)).strftime('%Y-%m-%d')))

    def test_trace_item_matches_a_ref_value_for_other_kinds(self):
        with self.runtime.database.transaction() as uow:
            # A reminder after the reminders_schedules migration: the payload row and its message schedule share the id.
            uow.connection.execute("INSERT INTO reminders(id,creator_id,authority_principal_id,recipient_id,text,created_at) "
                                   "VALUES('rem',?,?,?,'A reminder','now')", (self.worker, self.worker, self.worker))
            uow.connection.execute("INSERT INTO schedules(id,scope,name,created_by,created_at,updated_at,when_json,action_kind,"
                                   "action_ref_json,status) VALUES('rem','global','A reminder',?,'now','now',"
                                   "'{\"kind\":\"once\",\"at\":\"2030-01-01T00:00:00.000000Z\",\"timezone\":\"UTC\"}','message',"
                                   "'{\"reminder_id\":\"rem\",\"target\":\"agent\"}','active')", (self.worker,))
        identity = self.raise_({'items': [{'kind': 'reminder', 'id': 'rem'}]})['flare']['id']
        conn = store.open_trace(self.runtime.paths.instance_root)
        self.addCleanup(conn.close)
        store.upsert(conn, [{'source': 'test:' + name, 'producer': 'transcript', 'kind': 'tool_call',
                             'ts': self.now, 'agent_id': self.worker, 'actor': 'agent', 'summary': name, 'refs': refs}
                            for name, refs in [('match', {'unusual_key': 'rem'}), ('substring', {'unusual_key': 'reminder'})]])
        shown = self.ok('flare_get', {'flare_id': identity})['items'][0]
        events = shown['events']
        self.assertEqual(len(events), 1)
        self.assertIn('match', events[0])
        self.assertEqual(shown['title'], 'A reminder')
        with self.runtime.database.read() as uow:
            self.assertEqual(Flares.item(uow, 'reminder', 'rem'), {'title': 'A reminder', 'state': 'active'})

    def test_trace_paging_and_item_limit(self):
        with self.runtime.database.read() as uow:
            project = uow.connection.execute('SELECT id FROM projects LIMIT 1').fetchone()['id']
        identity = self.raise_({'items': [{'kind': 'project', 'id': project}]})['flare']['id']
        conn = store.open_trace(self.runtime.paths.instance_root)
        self.addCleanup(conn.close)
        store.upsert(conn, [{'source': 'test:page:' + str(i), 'producer': 'transcript', 'kind': 'tool_call',
                             'ts': self.now - timedelta(seconds=200-i), 'agent_id': self.worker, 'actor': 'agent',
                             'summary': ('line %03d ' % i) + 'x' * 180, 'refs': {'project_id': project}}
                            for i in range(150)])
        page = self.ok('flare_get', {'flare_id': identity})
        self.assertLess(len(__import__('json').dumps(page)), 30000)
        self.assertGreater(len(page['items'][0]['events']), 0)
        self.assertLessEqual(len(page['items'][0]['events']), 50)
        self.assertIn('line 149', page['items'][0]['events'][-1])
        self.assertLessEqual(len(__import__('json').dumps(page['items'][0]['events'])), 12000)
        self.assertTrue(page['items'][0]['events_truncated'])
        self.assertIsNotNone(page['next_cursor'])
        count = len(page['before'])
        while page['next_cursor'] is not None:
            page = self.ok('flare_get', {'flare_id': identity, 'cursor': page['next_cursor']})
            self.assertEqual(set(page), {'id', 'before', 'next_cursor'})
            self.assertLess(len(__import__('json').dumps(page)), 30000)
            count += len(page['before'])
        self.assertEqual(count, 150)

    def test_long_message_uses_trace_open_notice(self):
        identity = self.raise_()['flare']['id']
        conn = store.open_trace(self.runtime.paths.instance_root)
        self.addCleanup(conn.close)
        store.upsert(conn, [{'source': 'test:long', 'producer': 'transcript', 'kind': 'owner_message',
                             'ts': self.now, 'agent_id': self.worker, 'actor': 'owner', 'full': 1, 'summary': 'message'}])
        with patch('qorqut.trace.read.read_event_body', return_value='x' * 50000):
            page = self.ok('flare_get', {'flare_id': identity})
        self.assertLess(len(__import__('json').dumps(page)), 30000)
        self.assertIn('trace_open event_id', page['before'][0])

    def test_policy(self):
        from qorqut.composition.policy import resolve_operation_policy
        for name in ('flare_raise', 'flares_list', 'flare_get', 'flare_close'):
            actual = [resolve_operation_policy(name, {}, {}, self.runtime.registry, role_id=role, scope='global').mode
                      for role in ('learning-applier', 'ordubashy', 'session')]
            expected = {'flare_raise': ['allow', 'allow', 'allow'], 'flares_list': ['allow', 'allow', 'deny'],
                        'flare_get': ['allow', 'allow', 'deny'], 'flare_close': ['allow', 'deny', 'deny']}
            self.assertEqual(actual, expected[name])


class FlareUpgradeTests(__import__('unittest').TestCase):
    def test_apply_revert_and_held_flares(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from qorqut.migration import upgrade
        from qorqut.extensions import NO_EXTENSIONS
        from qorqut_operations.contracts import DomainError
        from qorqut_operations.storage.database import Database
        with TemporaryDirectory() as directory:
            path = Path(directory) / 'operations.sqlite3'
            states = upgrade.chain(NO_EXTENSIONS, tables=())
            # Start at the state just before flares; every later step (flares and whatever came after it) is pending.
            position = upgrade.STATES.index('flares')
            later = list(upgrade.STATES[position:])
            database = Database(path, assembly=states[position - 1][0])
            database.initialize_target()
            database.close()
            from contextlib import closing
            with closing(sqlite3.connect(path, isolation_level=None)) as conn:
                self.assertEqual(upgrade.apply(conn)['added'], later)
                self.assertEqual(upgrade.apply(conn)['added'], [])
                self.assertEqual(upgrade.apply(conn)['added'], [])
                conn.execute("INSERT INTO flares(id,agent_id,raised_at,state) VALUES('f','agent','now','open')")
                with self.assertRaises(DomainError):
                    upgrade.revert(conn, to='attention_state')
                self.assertEqual(upgrade.revert(conn, to='attention_state', discard_rows=True)['removed'], later)
                self.assertEqual(upgrade.apply(conn)['added'], later)
