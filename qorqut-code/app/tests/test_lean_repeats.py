"""A long text that stands twice in one answer is written once, and the second place leads to the first."""
from types import SimpleNamespace as NS
import unittest

from qorqut.transport import lean
from qorqut.transport.mcp_presentation import RESULT_CHARACTER_BUDGET

LONG = 'The supplier wants the signed form back\nbefore the goods leave the harbour. ' * 3


def answer(data, operation='signoffs_get', **arguments):
    call = lean.Call(NS(), 'agent', None, operation, arguments)
    return lean.shape(call, {'status': 'ok', 'data': data})['data']


class RepeatsTests(unittest.TestCase):
    def test_the_second_copy_names_the_place_of_the_first(self):
        data = {'signoff': {'id': 'abc234', 'fields': [{'label': 'Letter', 'value': LONG}, {'label': 'Copy', 'value': LONG}],
                            'draft': {'letter': LONG, 'subject': LONG + 'Regards'}}}
        said = answer(data)['signoff']
        pointer = '(same text as signoff.fields[0].value: "The supplier wants the signed form back…")'
        self.assertEqual([field['value'] for field in said['fields']], [LONG, pointer])
        self.assertEqual(said['draft'], {'letter': pointer, 'subject': LONG + 'Regards'})

    def test_what_a_run_returned_stands_whole(self):
        data = {'runs': [{'id': 'abc234', 'summary': LONG, 'output': {'letter': LONG}}]}
        self.assertEqual(answer(data, 'workflow_runs_list'), data)

    def test_titles_links_and_short_texts_stay(self):
        link = 'https://example.com/' + 'a' * 200
        data = {'items': [{'id': name, 'title': LONG, 'link': link, 'note': 'Call the harbour'} for name in ('abc234', 'abc235')]}
        self.assertEqual(answer(data, 'tasks_list'), data)

    def test_other_reads_full_detail_and_an_answer_that_is_cut_to_size_stay_as_they_are(self):
        data = {'letter': LONG, 'copy': LONG}
        self.assertEqual(answer(data, 'inbox_list'), data)
        self.assertEqual(answer(data, response_detail='full'), data)
        large = {**data, 'rest': 'x' * RESULT_CHARACTER_BUDGET}
        self.assertEqual(answer(large), large)


if __name__ == '__main__':
    unittest.main()
