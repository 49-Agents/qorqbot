"""Per-table write counters: which watched tables a write unit changed, and what the change feed does with that.

``TempTriggerSpike`` proves the mechanism the counters rest on, with the real ``Database`` and a real store in WAL mode:
TEMP triggers on main-database tables write into a TEMP record table of their own connection, inside the unit that made the
change. The helper ``record_triggers`` below is only the SQL of the idea; the real code that creates them is ``Database``."""
from pathlib import Path
import sqlite3
import tempfile
import unittest

from qorqut_operations.contracts import DomainError
from qorqut_operations.storage.database import Database

from qorqut.composition.assembly import host_assembly
from qorqut.service.changes import ChangeFeed

RECORD = 'qorqut_touched'


def record_triggers(connection, names):
    """Make the TEMP record table and one TEMP trigger per operation and existing table name; drop the ones that are gone."""
    connection.execute(f'CREATE TEMP TABLE IF NOT EXISTS {RECORD}(name TEXT PRIMARY KEY) WITHOUT ROWID')
    present = {row[0] for row in connection.execute("SELECT name FROM main.sqlite_master WHERE type='table'")}
    wanted = {f'qorqut_watch_{name}_{operation.lower()}': (name, operation)
              for name in names if name in present for operation in ('INSERT', 'UPDATE', 'DELETE')}
    found = {row[0] for row in connection.execute(
        "SELECT name FROM temp.sqlite_master WHERE type='trigger' AND name LIKE 'qorqut_watch_%'")}
    for trigger in found - wanted.keys():
        connection.execute(f'DROP TRIGGER temp."{trigger}"')
    for trigger, (name, operation) in wanted.items():
        if trigger not in found:
            connection.execute(f'CREATE TEMP TRIGGER "{trigger}" AFTER {operation} ON main."{name}" '
                               f"BEGIN INSERT OR IGNORE INTO {RECORD} VALUES('{name}'); END")


def recorded(connection):
    return [row[0] for row in connection.execute(f'SELECT name FROM {RECORD} ORDER BY name')]


class StoreCase(unittest.TestCase):
    """A real store (the host's whole schema) in a temporary folder, in WAL mode."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.feed = ChangeFeed()
        self.database = Database(Path(directory.name).resolve() / 'operations.sqlite', assembly=host_assembly(self.feed))
        self.database.initialize_target()
        self.database.enable_wal()
        self.addCleanup(self.database.close)

    def sequence(self, uow, name, value=0):
        uow.connection.execute('INSERT INTO change_sequences(name,value) VALUES(?,?)', (name, value))

    def maintenance(self, uow):
        uow.connection.execute("INSERT OR REPLACE INTO maintenance_state(id,state,created_at,updated_at) "
                               "VALUES('service','open','2026-11-20T09:00:00.000000Z','2026-11-20T09:00:00.000000Z')")

    def principal(self, uow, identity):
        uow.repository('principals').insert({'id': identity, 'kind': 'human', 'display_name': 'Owner'})

    def journal_mode(self):
        connection = sqlite3.connect(self.database.path)
        try:
            return connection.execute('PRAGMA journal_mode').fetchone()[0]
        finally:
            connection.close()


class TempTriggerSpike(StoreCase):
    """What the counters stand on: if one of these cannot be made true, the counters cannot be built this way."""

    def prepare(self):
        """One committed unit that makes the record table and the triggers, as the real code does before a unit's writes."""
        with self.database.transaction() as uow:
            record_triggers(uow.connection, ['change_sequences'])
            return uow.connection

    def test_the_store_is_in_wal_mode(self):
        self.assertEqual(self.journal_mode(), 'wal')

    def test_a_trigger_fires_inside_transaction_and_write_if_needed_units(self):
        connection = self.prepare()
        with self.database.transaction() as uow:
            self.assertIs(uow.connection, connection)       # the pooled connection, with its TEMP objects
            self.sequence(uow, 'one')
            self.principal(uow, 'unwatched')
            self.assertEqual(recorded(uow.connection), ['change_sequences'])    # only the watched table, inside the unit
            uow.connection.execute(f'DELETE FROM {RECORD}')
            uow.connection.execute("UPDATE change_sequences SET value=value+1 WHERE name='one'")
            self.assertEqual(recorded(uow.connection), ['change_sequences'])
            uow.connection.execute(f'DELETE FROM {RECORD}')
            uow.connection.execute("DELETE FROM change_sequences WHERE name='one'")
            self.assertEqual(recorded(uow.connection), ['change_sequences'])
            uow.connection.execute(f'DELETE FROM {RECORD}')
        seen = []

        def body(uow):
            self.assertTrue(hasattr(uow.connection, '_attempt'))    # the optimistic handle, not the connection itself
            self.sequence(uow, 'two')
            seen.extend(recorded(uow.connection))
        self.database.write_if_needed(body)
        self.assertEqual(seen, ['change_sequences'])

    def test_a_rolled_back_unit_leaves_nothing_recorded(self):
        connection = self.prepare()
        # A refusal the operation chose to make leaves the connection sound, so the next unit reuses it.
        with self.assertRaises(DomainError):
            with self.database.transaction() as uow:
                self.sequence(uow, 'gone')
                self.assertEqual(recorded(uow.connection), ['change_sequences'])
                raise DomainError('forbidden', 'Refused')
        with self.assertRaises(DomainError):
            def refused(uow):
                self.sequence(uow, 'gone')
                self.assertEqual(recorded(uow.connection), ['change_sequences'])
                raise DomainError('forbidden', 'Refused')
            self.database.write_if_needed(refused)
        with self.database.transaction() as uow:
            self.assertIs(uow.connection, connection)
            self.assertEqual(recorded(uow.connection), [])
            self.assertEqual(uow.connection.execute("SELECT COUNT(*) FROM change_sequences WHERE name='gone'").fetchone()[0], 0)

    def test_read_units_are_unaffected_and_still_refuse_writes(self):
        connection = self.prepare()
        with self.database.transaction() as uow:
            self.sequence(uow, 'seed')
            uow.connection.execute(f'DELETE FROM {RECORD}')
        with self.database.read() as uow:
            self.assertIs(uow.connection, connection)       # the same pooled connection, now in a read unit
            self.assertEqual(uow.connection.execute("SELECT COUNT(*) FROM change_sequences WHERE name='seed'").fetchone()[0], 1)
            with self.assertRaises(sqlite3.OperationalError):
                self.sequence(uow, 'refused')
            with self.assertRaises(sqlite3.OperationalError):       # the record is not writable here either, so nothing can
                uow.connection.execute(f"INSERT INTO {RECORD} VALUES('x')")      # be recorded, and no trigger can be made
            with self.assertRaises(sqlite3.OperationalError):
                record_triggers(uow.connection, ['principals'])
            self.assertEqual(recorded(uow.connection), [])
        with self.database.transaction() as uow:
            self.assertEqual(recorded(uow.connection), [])

    def test_pooled_connections_reused_across_units_keep_working(self):
        connection = self.prepare()
        for number in range(5):
            with self.database.transaction() as uow:
                self.assertIs(uow.connection, connection)
                self.sequence(uow, f'row{number}')
                self.assertEqual(recorded(uow.connection), ['change_sequences'])
                uow.connection.execute(f'DELETE FROM {RECORD}')
            with self.database.read() as uow:
                self.assertIs(uow.connection, connection)
                self.assertEqual(recorded(uow.connection), [])
        with self.database.read() as uow:
            self.assertEqual(uow.connection.execute('SELECT COUNT(*) FROM change_sequences WHERE name LIKE "row%"').fetchone()[0], 5)

    def test_changes_made_by_cascades_and_replaces_are_recorded(self):
        self.prepare()
        with self.database.transaction() as uow:
            uow.connection.execute('CREATE TABLE parent_table(id INTEGER PRIMARY KEY)')
            uow.connection.execute('CREATE TABLE child_table(id INTEGER PRIMARY KEY, parent_id INTEGER NOT NULL '
                                   'REFERENCES parent_table(id) ON DELETE CASCADE, value TEXT)')
            uow.connection.execute('INSERT INTO parent_table(id) VALUES(1)')
            uow.connection.execute("INSERT INTO child_table(id,parent_id,value) VALUES(1,1,'a')")
            record_triggers(uow.connection, ['child_table'])
        with self.database.transaction() as uow:
            self.assertEqual(recorded(uow.connection), [])
            uow.connection.execute('DELETE FROM parent_table WHERE id=1')       # the child row goes with it
            self.assertEqual(uow.connection.execute('SELECT COUNT(*) FROM child_table').fetchone()[0], 0)
            self.assertEqual(recorded(uow.connection), ['child_table'])
            uow.connection.execute(f'DELETE FROM {RECORD}')
            uow.connection.execute('INSERT INTO parent_table(id) VALUES(2)')
            uow.connection.execute("INSERT OR REPLACE INTO child_table(id,parent_id,value) VALUES(7,2,'b')")
            uow.connection.execute(f'DELETE FROM {RECORD}')
            uow.connection.execute("INSERT OR REPLACE INTO child_table(id,parent_id,value) VALUES(7,2,'c')")
            self.assertEqual(recorded(uow.connection), ['child_table'])
            uow.connection.execute(f'DELETE FROM {RECORD}')
            uow.connection.execute("INSERT INTO child_table(id,parent_id,value) VALUES(8,2,'d') "
                                   "ON CONFLICT(id) DO UPDATE SET value='e'")
            uow.connection.execute(f'DELETE FROM {RECORD}')
            uow.connection.execute("INSERT INTO child_table(id,parent_id,value) VALUES(8,2,'d') "
                                   "ON CONFLICT(id) DO UPDATE SET value='f'")
            self.assertEqual(recorded(uow.connection), ['child_table'])
            uow.connection.execute(f'DELETE FROM {RECORD}')
            uow.connection.execute('DELETE FROM child_table')                  # a delete with no condition
            self.assertEqual(recorded(uow.connection), ['child_table'])

    def test_a_table_created_after_the_connection_opened_is_watched_from_the_next_unit(self):
        connection = self.prepare()
        with self.database.transaction() as uow:
            uow.connection.execute('CREATE TABLE late_table(id INTEGER PRIMARY KEY, value TEXT)')
        names = ['change_sequences', 'late_table']
        with self.database.transaction() as uow:
            record_triggers(uow.connection, names)
        with self.database.transaction() as uow:
            self.assertIs(uow.connection, connection)
            uow.connection.execute("INSERT INTO late_table(value) VALUES('a')")
            self.assertEqual(recorded(uow.connection), ['late_table'])

    def test_a_table_dropped_and_recreated_is_watched_again(self):
        connection = self.prepare()
        names = ['change_sequences', 'late_table']
        with self.database.transaction() as uow:
            uow.connection.execute('CREATE TABLE late_table(id INTEGER PRIMARY KEY, value TEXT)')
            record_triggers(uow.connection, names)
        with self.database.read() as uow:
            before = uow.connection.execute('PRAGMA main.schema_version').fetchone()[0]
        with self.database.transaction() as uow:
            uow.connection.execute('DROP TABLE late_table')
            uow.connection.execute('CREATE TABLE late_table(id INTEGER PRIMARY KEY, value TEXT, more TEXT)')
        with self.database.transaction() as uow:
            self.assertIs(uow.connection, connection)
            # The migration dropped the old table's TEMP triggers with it, and the schema version moved: a check of that
            # version at the start of the next write unit is what notices.
            self.assertNotEqual(uow.connection.execute('PRAGMA main.schema_version').fetchone()[0], before)
            uow.connection.execute("INSERT INTO late_table(value) VALUES('lost')")
            self.assertEqual(recorded(uow.connection), [])
        with self.database.transaction() as uow:
            record_triggers(uow.connection, names)
        with self.database.transaction() as uow:
            uow.connection.execute("INSERT INTO late_table(value) VALUES('seen')")
            self.assertEqual(recorded(uow.connection), ['late_table'])


class ChangeFeedTableTests(unittest.TestCase):
    """What the change feed does with the tables a commit touched, without any database."""

    def commit(self, feed, *tables, wrote=True, operation='unit'):
        feed.publish_commit(captured=[], operation=operation, project_id=None, wrote=wrote, touched_tables=tables)

    def test_only_plain_table_names_can_be_watched(self):
        feed = ChangeFeed()
        feed.watch_tables(['native_replies', 'native_reads'])
        feed.watch_tables(['native_reads'], kind='attention')
        self.assertEqual(feed.watched_tables(), frozenset({'native_replies', 'native_reads'}))
        for bad in ('Replies', 'a b', 'x;drop', '', 'a"b'):
            with self.subTest(name=bad), self.assertRaises(ValueError):
                feed.watch_tables([bad])
        self.assertEqual(feed.watched_tables(), frozenset({'native_replies', 'native_reads'}))

    def test_the_watched_set_is_replaced_only_when_a_name_is_added(self):
        feed = ChangeFeed()
        self.assertEqual(feed.watched_tables(), frozenset())
        feed.watch_tables(['a_table'])
        first = feed.watched_tables()
        feed.watch_tables(['a_table'], kind='attention')    # a kind for a table already watched changes no trigger
        self.assertIs(feed.watched_tables(), first)
        feed.watch_tables(['b_table'])
        self.assertIsNot(feed.watched_tables(), first)

    def test_a_commit_moves_the_version_of_the_tables_it_touched_and_no_other(self):
        feed = ChangeFeed()
        feed.watch_tables(['a_table', 'b_table', 'c_table'])
        both, only_c = ['a_table', 'b_table'], ['c_table']
        before_both, before_c = feed.tables_version(both), feed.tables_version(only_c)
        self.commit(feed, 'a_table')
        after_a = feed.tables_version(both)
        self.assertNotEqual(after_a, before_both)
        self.assertEqual(feed.tables_version(only_c), before_c)
        self.commit(feed, 'b_table')
        self.assertNotEqual(feed.tables_version(both), after_a)
        self.assertEqual(feed.tables_version(only_c), before_c)
        # The same names in another order are the same value; an unrelated commit and an idle one move nothing.
        settled = feed.tables_version(both)
        self.assertEqual(feed.tables_version(['b_table', 'a_table']), settled)
        self.commit(feed, wrote=False)
        self.assertEqual(feed.tables_version(both), settled)

    def test_a_write_by_another_process_moves_every_table_version(self):
        feed = ChangeFeed()
        feed.watch_tables(['a_table', 'b_table'])
        before = feed.tables_version(['a_table']), feed.tables_version(['b_table'])
        feed.publish_wildcard()
        after = feed.tables_version(['a_table']), feed.tables_version(['b_table'])
        self.assertNotEqual(before[0], after[0])
        self.assertNotEqual(before[1], after[1])

    def test_a_table_nobody_watches_is_versioned_by_the_global_write_counter(self):
        feed = ChangeFeed()
        feed.watch_tables(['a_table'])
        before = feed.tables_version(['a_table', 'other_table'])
        self.commit(feed, 'a_table')        # moves a_table and counts as a write
        middle = feed.tables_version(['a_table', 'other_table'])
        self.assertNotEqual(middle, before)
        feed.publish_commit(captured=[], operation='unit', project_id=None, wrote=True)   # any other write at all
        self.assertNotEqual(feed.tables_version(['a_table', 'other_table']), middle)
        settled = feed.tables_version(['a_table'])
        feed.publish_commit(captured=[], operation='unit', project_id=None, wrote=True)
        self.assertEqual(feed.tables_version(['a_table']), settled)     # a watched table does not follow it

    def test_a_commit_that_touched_watched_tables_is_still_counted_as_a_write(self):
        feed = ChangeFeed()
        feed.watch_tables(['a_table'])
        before = feed.database_version()
        self.commit(feed, 'a_table')
        self.assertEqual(feed.database_version()[0], before[0] + 1)
        self.assertEqual(feed.database_version()[1], before[1])

    def test_a_table_without_a_kind_publishes_no_event_and_one_with_a_kind_publishes_it_at_global_scope(self):
        feed = ChangeFeed()
        feed.watch_tables(['quiet_table'])
        feed.watch_tables(['loud_table', 'louder_table'], kind='attention')
        subscriber = feed.subscribe()
        self.commit(feed, 'quiet_table')
        self.assertTrue(subscriber.queue.empty())
        self.assertEqual(feed.replay_since(0), [])
        before = feed.versions(['attention'], 'global')
        self.commit(feed, 'quiet_table', 'loud_table', operation='some_operation')
        event = subscriber.queue.get_nowait()
        self.assertEqual((event['kinds'], event['tables'], event['project_id'], event['operation']),
                         (['attention'], [], None, 'some_operation'))
        self.assertGreater(feed.version('attention', 'global'), before['attention'])
        self.assertEqual(feed.route_versions(('attention',), 'some-project').keys(), {('attention', 'global')})
        self.assertEqual([item['seq'] for item in feed.replay_since(event['seq'] - 1)], [event['seq']])
        self.commit(feed, 'quiet_table')
        self.assertTrue(subscriber.queue.empty())
        self.commit(feed, 'louder_table')
        self.assertEqual(subscriber.queue.get_nowait()['kinds'], ['attention'])

    def test_a_kind_joins_the_kinds_the_captured_rows_already_gave(self):
        feed = ChangeFeed()
        feed.watch_tables(['loud_table'], kind='attention')
        subscriber = feed.subscribe()
        row = {'table': 'signoffs', 'scope': 'project-a', 'kinds': {'signoffs'}}
        feed.publish_commit(captured=[row], operation='unit', project_id='project-a', touched_tables=['loud_table'])
        event = subscriber.queue.get_nowait()
        self.assertEqual((event['tables'], event['kinds']), (['signoffs'], ['attention', 'signoffs', 'tasks']))
        self.assertEqual(feed.version('signoffs', 'project-a'), event['seq'])
        self.assertEqual(feed.version('attention', 'global'), event['seq'])
        self.assertEqual(feed.version('attention', 'project-a'), 0)


class DatabaseWatchTests(StoreCase):
    """A real store: ``Database`` records the watched tables a write unit changed and tells the change feed after the commit."""

    def moves(self, names, write):
        """Whether ``write`` (run as one unit) moved the version of ``names``."""
        before = self.feed.tables_version(names)
        write()
        return self.feed.tables_version(names) != before

    def in_unit(self, body):
        def run():
            with self.database.transaction() as uow:
                body(uow)
        return run

    def test_a_write_unit_moves_the_versions_of_the_watched_tables_it_changed(self):
        self.feed.watch_tables(['change_sequences', 'principals'])
        sequences, principals = ['change_sequences'], ['principals']
        self.assertTrue(self.moves(sequences, self.in_unit(lambda uow: self.sequence(uow, 'one'))))
        self.assertFalse(self.moves(principals, self.in_unit(lambda uow: self.sequence(uow, 'two'))))
        self.assertTrue(self.moves(principals, self.in_unit(lambda uow: self.principal(uow, 'owner'))))
        self.assertFalse(self.moves(sequences, self.in_unit(lambda uow: self.principal(uow, 'second'))))
        self.assertTrue(self.moves(sequences, self.in_unit(
            lambda uow: uow.connection.execute("UPDATE change_sequences SET value=value+1 WHERE name='one'"))))
        self.assertTrue(self.moves(sequences, self.in_unit(
            lambda uow: uow.connection.execute("DELETE FROM change_sequences WHERE name='one'"))))

    def test_a_unit_that_changed_no_watched_table_moves_nothing(self):
        self.feed.watch_tables(['change_sequences', 'principals'])
        names = ['change_sequences', 'principals']
        self.assertFalse(self.moves(names, self.in_unit(self.maintenance)))     # a table nobody watches
        self.assertFalse(self.moves(names, self.in_unit(lambda uow: uow.connection.execute('SELECT 1').fetchone())))
        self.assertFalse(self.moves(names, self.in_unit(
            lambda uow: uow.connection.execute("UPDATE change_sequences SET value=1 WHERE name='nobody'"))))   # no row matched
        before = self.feed.tables_version(names)
        with self.database.read():
            pass
        self.assertEqual(self.feed.tables_version(names), before)

    def test_a_rolled_back_unit_moves_nothing_and_a_later_unit_reports_only_its_own_tables(self):
        self.feed.watch_tables(['change_sequences', 'principals'])
        names = ['change_sequences', 'principals']

        def refused(uow):
            self.sequence(uow, 'gone')
            raise DomainError('forbidden', 'Refused')
        with self.assertRaises(DomainError):
            self.in_unit(refused)()
        self.assertFalse(self.moves(names, lambda: None))
        before = self.feed.tables_version(names)
        with self.assertRaises(DomainError):
            self.in_unit(refused)()
        self.assertEqual(self.feed.tables_version(names), before)
        self.assertFalse(self.moves(['principals'], self.in_unit(lambda uow: self.sequence(uow, 'kept'))))
        self.assertFalse(self.moves(['change_sequences'], self.in_unit(lambda uow: self.principal(uow, 'owner'))))

    def test_write_if_needed_units_report_their_tables_too(self):
        self.feed.watch_tables(['change_sequences', 'principals'])
        self.assertTrue(self.moves(['change_sequences'], lambda: self.database.write_if_needed(lambda uow: self.sequence(uow, 'a'))))
        self.assertFalse(self.moves(['principals'], lambda: self.database.write_if_needed(lambda uow: self.sequence(uow, 'b'))))
        self.assertFalse(self.moves(['change_sequences', 'principals'],
                                    lambda: self.database.write_if_needed(lambda uow: uow.connection.execute('SELECT 1').fetchone())))
        self.assertTrue(self.moves(['principals'], lambda: self.database.write_if_needed(lambda uow: self.principal(uow, 'owner'))))

    def test_a_watch_registered_after_connections_were_pooled_applies_from_the_next_write_unit(self):
        for number in range(3):
            with self.database.transaction() as uow:
                self.principal(uow, f'early{number}')
        with self.database.read() as uow:
            connection = uow.connection
        self.feed.watch_tables(['change_sequences'])
        self.assertTrue(self.moves(['change_sequences'], self.in_unit(lambda uow: self.sequence(uow, 'one'))))
        with self.database.read() as uow:
            self.assertIs(uow.connection, connection)       # the same connection served both
        self.feed.watch_tables(['principals'])
        self.assertTrue(self.moves(['principals'], self.in_unit(lambda uow: self.principal(uow, 'late'))))

    def test_a_watch_of_a_table_that_does_not_exist_yet_is_picked_up_when_it_is_created(self):
        self.feed.watch_tables(['change_sequences', 'extension_rows'])
        self.assertTrue(self.moves(['change_sequences'], self.in_unit(lambda uow: self.sequence(uow, 'one'))))
        with self.database.transaction() as uow:
            uow.connection.execute('CREATE TABLE extension_rows(id INTEGER PRIMARY KEY, value TEXT)')
        write = self.in_unit(lambda uow: uow.connection.execute("INSERT INTO extension_rows(value) VALUES('a')"))
        self.assertTrue(self.moves(['extension_rows'], write))
        self.assertFalse(self.moves(['extension_rows'], self.in_unit(lambda uow: self.sequence(uow, 'two'))))

    def test_a_table_dropped_and_recreated_is_still_watched(self):
        self.feed.watch_tables(['extension_rows'])
        with self.database.transaction() as uow:
            uow.connection.execute('CREATE TABLE extension_rows(id INTEGER PRIMARY KEY, value TEXT)')
        write = self.in_unit(lambda uow: uow.connection.execute("INSERT INTO extension_rows(value) VALUES('a')"))
        self.assertTrue(self.moves(['extension_rows'], write))
        with self.database.transaction() as uow:
            uow.connection.execute('DROP TABLE extension_rows')
            uow.connection.execute('CREATE TABLE extension_rows(id INTEGER PRIMARY KEY, value TEXT, more TEXT)')
        self.assertTrue(self.moves(['extension_rows'], write))
        self.assertTrue(self.moves(['extension_rows'], write))

    def test_a_connection_that_replaced_a_failed_one_is_set_up_again(self):
        self.feed.watch_tables(['change_sequences'])
        with self.database.transaction() as uow:
            first = uow.connection
            self.sequence(uow, 'one')
        with self.assertRaises(RuntimeError):       # an unexpected failure: the connection is closed, not pooled again
            with self.database.transaction() as uow:
                self.sequence(uow, 'two')
                raise RuntimeError('unexpected')
        with self.database.transaction() as uow:
            self.assertIsNot(uow.connection, first)
        self.assertTrue(self.moves(['change_sequences'], self.in_unit(lambda uow: self.sequence(uow, 'three'))))

    def test_the_connection_sets_nothing_up_while_nothing_is_watched(self):
        with self.database.transaction() as uow:
            self.sequence(uow, 'one')
            names = {row[0] for row in uow.connection.execute('SELECT name FROM temp.sqlite_master')}
        self.assertEqual(names, set())

    def test_a_write_by_another_process_is_seen_only_through_the_wildcard(self):
        self.feed.watch_tables(['change_sequences'])
        with self.database.transaction() as uow:
            self.principal(uow, 'owner')
        outside = sqlite3.connect(self.database.path)
        self.addCleanup(outside.close)
        names = ['change_sequences']
        before = self.feed.tables_version(names)
        outside.execute("INSERT INTO change_sequences(name,value) VALUES('outside',0)")
        outside.commit()
        self.assertEqual(self.feed.tables_version(names), before)
        self.feed.publish_wildcard()    # what the external-writer ticker does on its next second
        self.assertNotEqual(self.feed.tables_version(names), before)

    def test_a_commit_that_touched_a_table_with_a_kind_publishes_that_kind_after_the_commit(self):
        self.feed.watch_tables(['change_sequences'], kind='attention')
        subscriber = self.feed.subscribe()
        with self.database.transaction() as uow:
            self.principal(uow, 'owner')        # captured by the change feed, but not one of the watched tables
        event = subscriber.queue.get_nowait()
        self.assertNotIn('attention', event['kinds'])
        self.assertTrue(subscriber.queue.empty())
        with self.assertRaises(DomainError):
            with self.database.transaction() as uow:
                self.sequence(uow, 'gone')
                raise DomainError('forbidden', 'Refused')
        self.assertTrue(subscriber.queue.empty())
        with self.database.transaction() as uow:
            self.sequence(uow, 'one')
        event = subscriber.queue.get_nowait()
        self.assertEqual((event['kinds'], event['tables']), (['attention'], []))
        self.assertTrue(subscriber.queue.empty())
        self.database.write_if_needed(lambda uow: self.sequence(uow, 'two'))
        self.assertEqual(subscriber.queue.get_nowait()['kinds'], ['attention'])


if __name__ == '__main__':
    unittest.main()
