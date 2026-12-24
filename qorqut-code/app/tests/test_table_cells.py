"""Table filters and schema edits through the Operations API."""
from test_single_source import Fixture


class TableCellTests(Fixture):
    def create(self, columns, kind='general'):
        result = self.invoke(self.lead, 'tables_create', {'title': 'Contacts', 'columns': columns, 'table_kind': kind})
        self.table_id = self.ok(result)['table']['id']

    def write(self, operation, **args):
        return self.invoke(self.lead, operation, {'table_id': self.table_id, **args},
                           revision_of=('data_tables', self.table_id))

    def rows(self, **filters):
        result = self.invoke(self.lead, 'tables_rows_list', {'table_id': self.table_id, **filters})
        return [dict(row['cells']) for row in self.ok(result)['items']]

    def test_numbers_compare_by_value_but_json_preserves_types_and_missing_is_not_null(self):
        self.create([{'id': 'n', 'name': 'Number', 'type': 'number'},
                     {'id': 'j', 'name': 'JSON', 'type': 'json'}])
        cells = [{'n': 1, 'j': True}, {'n': 1.0, 'j': 1}, {'n': None}, {'j': {'b': 2, 'a': 1}}]
        self.ok(self.write('tables_rows_write', rows=[{'cells': c} for c in cells]))
        self.assertEqual(self.rows(equals={'n': 1.0}), cells[:2])
        self.assertEqual(self.rows(equals={'j': True}), cells[:1])
        self.assertEqual(self.rows(equals={'j': 1}), cells[1:2])
        self.assertEqual(self.rows(equals={'n': None}), cells[2:3])
        self.assertEqual(self.rows(equals={'j': {'a': 1, 'b': 2}}), cells[3:])

    def test_projected_columns_cannot_be_used_as_local_cells(self):
        self.create([{'id': 'label', 'name': 'Label', 'type': 'text', 'record_field': 'title'}], 'crm')
        cells = {'label': 'Ayla'}
        self.refused(self.write('crm_entries_add', create={'title': 'Ayla'}, cells=cells), 'edit the record itself')
        self.refused(self.invoke(self.lead, 'crm_entries_list', {'table_id': self.table_id, 'equals': cells}),
                     'Filter on local columns only')
        self.refused(self.invoke(self.lead, 'crm_entries_list', {'table_id': self.table_id, 'order_by': 'label'}),
                     'Sort by a local')

    def test_schema_edits_validate_retained_cells_and_remove_only_dropped_local_cells(self):
        keep = {'id': 'name', 'name': 'Name', 'type': 'text'}
        drop = {'id': 'old', 'name': 'Old', 'type': 'number'}
        title = {'id': 'title', 'name': 'Title', 'type': 'text', 'record_field': 'title'}
        for kind in ('general', 'crm'):
            with self.subTest(kind=kind):
                projections = [title] if kind == 'crm' else []
                self.create([keep, drop, *projections], kind)
                cells = {'name': 'Straße', 'old': 2}
                if kind == 'crm':
                    self.ok(self.write('crm_entries_add', create={'title': 'Ayla'}, cells=cells))
                else:
                    self.ok(self.write('tables_rows_write', rows=[{'cells': cells}]))
                self.refused(self.write('tables_update', changes={'columns': [dict(keep, type='number'), *projections]}),
                             'Column name expects number')
                self.assertEqual(self.rows()[0]['old'], 2)
                self.ok(self.write('tables_update', changes={'columns': [keep, *projections]}))
                expected = {'name': 'Straße'}
                if kind == 'crm':
                    expected['title'] = 'Ayla'
                self.assertEqual(self.rows(query='STRASSE'), [expected])
