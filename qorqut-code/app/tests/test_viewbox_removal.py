"""The link-board archive covers every owner and the schema reverts empty."""
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from qorqut.migration import upgrade, viewbox_tables
from qorqut.migration.permanent_worker_export import export_rows, export_viewbox


class ViewboxRemovalTests(unittest.TestCase):
    def test_export_then_drop_and_empty_revert_preserves_other_data(self):
        with tempfile.TemporaryDirectory() as directory, sqlite3.connect(':memory:') as connection:
            connection.execute('PRAGMA foreign_keys=ON')
            connection.execute('CREATE TABLE principals (id TEXT PRIMARY KEY)')
            connection.executemany('INSERT INTO principals(id) VALUES(?)', [('owner',), ('worker',)])
            viewbox_tables.backward(connection)
            connection.executemany('INSERT INTO agent_viewbox_boards VALUES(?,1,?)', [('owner', 'now'), ('worker', 'now')])
            connection.executemany('INSERT INTO agent_viewbox_items VALUES(?,?,?,?,?,?,?,1)', [
                ('owner-item', 'owner', 'https://example.test/o', 'https://example.test/o', 'Owner', 'now', 'now'),
                ('worker-item', 'worker', 'https://example.test/w', 'https://example.test/w', 'Worker', 'now', 'now'),
            ])
            counts = export_viewbox(connection, directory)
            self.assertEqual(counts, {'agent_viewbox_boards': 2, 'agent_viewbox_items': 2})
            items = json.loads((Path(directory) / 'agent_viewbox_items.json').read_text())
            self.assertEqual({row['id'] for row in items}, {'owner-item', 'worker-item'})
            viewbox_tables.forward(connection, {})
            self.assertIsNone(connection.execute("SELECT name FROM sqlite_master WHERE name='agent_viewbox_items'").fetchone())
            viewbox_tables.backward(connection)
            self.assertEqual(connection.execute('SELECT count(*) FROM agent_viewbox_items').fetchone()[0], 0)
            self.assertEqual(connection.execute('SELECT count(*) FROM agent_viewbox_boards').fetchone()[0], 0)
            self.assertEqual(connection.execute('SELECT count(*) FROM principals').fetchone()[0], 2)
            self.assertEqual(connection.execute('PRAGMA foreign_key_check').fetchall(), [])

    def test_chain_derives_the_schema_before_and_after_removal(self):
        states = upgrade.chain(tables=())
        position = upgrade.STATES.index(viewbox_tables.NAME)
        self.assertIn(('table', 'agent_viewbox_items'), states[position - 1][1])
        self.assertNotIn(('table', 'agent_viewbox_items'), states[position][1])

    def test_row_export_preserves_blob_data(self):
        with tempfile.TemporaryDirectory() as directory, sqlite3.connect(':memory:') as connection:
            connection.execute('CREATE TABLE example (owner TEXT, payload BLOB)')
            connection.executemany('INSERT INTO example VALUES (?,?)', [('one', b'\x00\xff'), ('two', b'x')])
            path = Path(directory) / 'rows.json'
            self.assertEqual(export_rows(connection, 'example', 'owner=?', path, ('one',)), 1)
            self.assertEqual(json.loads(path.read_text()), [{'owner': 'one', 'payload': {'$base64': 'AP8='}}])


if __name__ == '__main__':
    unittest.main()
