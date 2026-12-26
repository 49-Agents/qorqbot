"""The lists with their field names once above the rows: every value must still be there, and belong to the same record."""
import copy
import json
import unittest

from qorqut.transport import coordinator_view
from qorqut.transport.coordinator_view import lists

PEOPLE = (('workers', 'worker_ids', 'workers_by_id'), ('assignees', 'assignee_ids', 'assignees_by_id'))


def envelope(**data):
    return {'status': 'ok', 'data': data}


def exact(value):
    """For a comparison that tells 1 from true and 1.0, and null from a missing field."""
    return json.dumps(value, sort_keys=True)


def unblocked(rows):
    found = []
    for entry in rows:
        if 'columns' not in entry:
            found.append(entry)
            continue
        for values in entry['rows']:
            row = dict(zip(entry['columns'], values, strict=True))
            if 'cells_columns' in entry:
                row['cells'] = dict(zip(entry['cells_columns'], row['cells'], strict=True))
            found.append(row)
    return found


def untabled(tasks):
    found = []
    for *values, other in tasks['rows']:
        row = {**dict(zip(tasks['columns'][:-1], values, strict=True)), **other}
        for field, ids, directory in PEOPLE:
            if ids in row:
                row[field] = [{'id': person, **tasks[directory][person]} for person in row.pop(ids)]
        found.append(row)
    return found


def table_row(number, **cells):
    return {'id': f'row{number:03}', 'position': number, 'revision': 1,
            'cells': {'name': f'Entry {number}', 'note': 'a text of some length', **cells}}


def person(ident, name='worker', **more):
    return {'id': ident, 'kind': 'agent', 'name': name, **more}


def task(number, **fields):
    return {'id': f'tsk{number:03}', 'revision': number, 'title': f'Task {number}', 'status': 'working', **fields}


class TableAndSessionTests(unittest.TestCase):
    def test_rows_of_one_shape_stand_under_one_set_of_names_and_a_different_row_stays_in_its_place(self):
        rows = [table_row(1, done=True), table_row(2, done=1), table_row(3, done=None),
                {'id': 'hidden', 'position': 4, 'revision': 1},                              # a record the reader may not see
                table_row(5), table_row(6, done=0.0), table_row(7, done={}), table_row(8, done='')]
        value = envelope(items=rows, table_revision=81, next_cursor='abc', cells_cut={'count': 1, 'read': 'full'})
        before = copy.deepcopy(value)
        said = coordinator_view.shape('tables_rows_list', {'table_id': 'x', 'columns': ['name', 'note', 'done']}, value)
        self.assertIsNot(said, value)
        self.assertEqual(value, before)
        items = said['data']['items']
        self.assertEqual(items[0]['cells_columns'], ['name', 'note', 'done'])
        self.assertEqual(items[1], rows[3])
        self.assertEqual(exact(unblocked(items)), exact(rows))
        self.assertEqual({key: item for key, item in said['data'].items() if key != 'items'},
                         {key: item for key, item in value['data'].items() if key != 'items'})

    def test_a_table_is_turned_only_when_the_call_chose_up_to_eight_columns(self):
        value = envelope(items=[table_row(1), table_row(2), table_row(3)])
        for columns in (None, [], 'name', [str(n) for n in range(lists.TABLE_COLUMNS + 1)]):
            with self.subTest(columns=columns):
                self.assertIsNone(lists.table_rows({} if columns is None else {'columns': columns}, value))
        self.assertIsNotNone(lists.table_rows({'columns': [str(n) for n in range(lists.TABLE_COLUMNS)]}, value))

    def test_sessions_are_blocked_without_a_cells_part(self):
        rows = [{'id': f's{n}', 'title': 'Check the mail', 'state': 'running', 'task_ids': ['abc123']} for n in range(4)]
        rows.insert(2, {'id': 'odd', 'title': 'Check the mail', 'state': 'cut', 'reason': 'restart', 'task_ids': []})
        said = coordinator_view.shape('sessions_list', {}, envelope(sessions=rows))['data']['sessions']
        self.assertEqual([entry.get('id') for entry in said], [None, 'odd', None])
        self.assertNotIn('cells_columns', said[0])
        self.assertEqual(exact(unblocked(said)), exact(rows))


class TaskTests(unittest.TestCase):
    def rows(self):
        return [task(1, workers=[person('man001', 'manager'), person('old001', ended=True)],
                     assignees=[person('man001', 'Manager')], due='2026-01-02', snoozed=False),
                task(2, status='waiting', workers=[person('old001', ended=True)], blocked_by=['tsk001'],
                     unresolved_blockers=['tsk001'], next_step=None),
                task(3, other='a field of this name', columns=1), task(4, workers=[])]

    def test_every_field_comes_back_and_each_role_names_its_person_its_own_way(self):
        value = envelope(tasks=self.rows(), same_in_all_tasks={'kind': 'ordinary'}, next_cursor=5)
        before = copy.deepcopy(value)
        said = coordinator_view.shape('tasks_list', {}, value)['data']
        self.assertEqual(value, before)
        table = said['tasks']
        self.assertEqual(table['columns'], ['id', 'revision', 'title', 'status', 'other'])
        self.assertEqual(table['workers_by_id']['man001']['name'], 'manager')
        self.assertEqual(table['assignees_by_id']['man001']['name'], 'Manager')
        self.assertEqual(table['workers_by_id']['old001'], {'kind': 'agent', 'name': 'worker', 'ended': True})
        self.assertEqual(table['rows'][0][4]['worker_ids'], ['man001', 'old001'])
        self.assertEqual(exact(untabled(table)), exact(self.rows()))
        self.assertEqual({key: item for key, item in said.items() if key != 'tasks'},
                         {'same_in_all_tasks': {'kind': 'ordinary'}, 'next_cursor': 5})

    def test_a_page_the_form_is_not_sure_of_keeps_its_own(self):
        rows = self.rows()
        pointing = [*rows, task(5, match='(same text as tasks[0].match: "The first words…")')]
        for why, changed in (
                ('one person shown two ways in a role', [*rows, task(5, workers=[person('old001')])]),
                ('a field with the name of the new one', [*rows, task(5, worker_ids=['man001'])]),
                ('a person without an id', [*rows, task(5, workers=[{'name': 'somebody'}])]),
                ('a row without a title', [*rows, {'id': 'tsk005', 'revision': 1, 'status': 'open'}]),
                ('a text that names a row by its place', pointing)):
            with self.subTest(why):
                self.assertIsNone(lists.tasks({}, envelope(tasks=changed)))

    def test_full_text_and_conditional_reads_keep_their_form(self):
        value = envelope(tasks=self.rows())
        for arguments, answer in (({'response_detail': 'full'}, value), ({'response_detail': 'text'}, value),
                                  ({'if_read_token': ''}, value), ({}, {**value, 'read_state': {'unchanged': False}})):
            with self.subTest(arguments=arguments):
                self.assertIs(coordinator_view.shape('tasks_list', arguments, answer), answer)
        self.assertIsNot(coordinator_view.shape('tasks_list', {'response_detail': 'compact'}, value), value)


if __name__ == '__main__':
    unittest.main()
