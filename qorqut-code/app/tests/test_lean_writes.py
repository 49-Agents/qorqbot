"""A write's receipt: what the caller sent is not sent back, and what the service made, changed or warns of always is."""
import unittest

from qorqut.transport import lean, mcp_presentation


def receipt(operation, arguments, data, **envelope):
    call = lean.Call(None, 'agent', 'conversation', operation, arguments)
    return lean.writes.shape(call, {'status': 'ok', 'data': data, **envelope})


class WriteReceiptTests(unittest.TestCase):
    def task(self, operation, arguments, task):
        return receipt(operation, arguments, {'task': mcp_presentation.task_receipt(operation, task, arguments)})['data']['task']

    def test_a_task_update_keeps_state_and_leaves_out_what_was_sent(self):
        task = {'id': 'abc234', 'revision': 8, 'status': 'waiting', 'work_status': 'needs_input', 'next_step': 'Call the printer',
                'status_line': 'x' * 300, 'snoozed_until': '2026-12-23T09:00:00.000000Z', 'snoozed': True, 'tags': ['print', 'shop'],
                'fields': {'colour': 'blue', 'size': 'A4'}, 'input_needed': True, 'input_version': 4,
                'input_requests': [{'id': 'card23', 'title': 'Which paper?', 'link_id': 'link23', 'created_at': '2026-12-22T09:00:00Z'}]}
        changes = {'next_step': 'Call the printer', 'status_line': 'x' * 300, 'snoozed_until': '2026-12-23T04:00:00-05:00',
                   'tags': ['shop', 'print'], 'fields': {'colour': 'blue'}, 'status': 'waiting'}
        self.assertEqual(self.task('tasks_update', {'task_id': 'abc234', 'changes': changes}, task), {
            'id': 'abc234', 'revision': 8, 'status': 'waiting', 'work_status': 'needs_input', 'snoozed': True, 'input_needed': True,
            'input_requests': [{'id': 'card23', 'title': 'Which paper?'}], 'fields': {'size': 'A4'}})

    def test_a_value_the_service_changed_stays(self):
        task = {'id': 'abc234', 'revision': 2, 'status': 'open', 'next_step': 'Call', 'snoozed_until': '2026-12-24T09:00:00.000000Z',
                'status_line': 'y' * 290, 'project_id': 'proj23', 'project_name': 'Shop',
                'assignees': [{'id': 'agent2', 'kind': 'agent', 'name': 'Printer', 'display_name': 'Printer'}]}
        kept = self.task('tasks_create', {'title': 'Print', 'next_step': 'Call ', 'snoozed_until': '2026-12-23T09:00:00Z',
                                          'status_line': 'y' * 300}, {**task, 'title': 'Print'})
        self.assertEqual((kept['next_step'], kept['snoozed_until'], kept['status_line']['characters']),
                         ('Call', '2026-12-24T09:00:00.000000Z', 290))
        self.assertEqual((kept['project_id'], kept['project_name'], kept['assignees']),
                         ('proj23', 'Shop', [{'id': 'agent2', 'name': 'Printer'}]))
        self.assertNotIn('title', kept)

    def test_an_outcome_report_says_what_is_left_and_counts_what_is_settled(self):
        row = {'revision': 3, 'description': 'Printed', 'evidence_requirement': 'A photo', 'evidence_reference': 'photo.png'}
        task = {'id': 'abc234', 'revision': 9, 'status': 'working', 'title': 'Print', 'project_id': 'proj23', 'outcomes': [
            {'id': 'out222', 'state': 'open', **row}, {'id': 'out333', 'state': 'satisfied', 'evidence_id': 'evid23', **row},
            {'id': 'out444', 'state': 'blocked', 'warning': 'No paper', **row}, {'id': 'out555', 'state': 'satisfied', **row}]}
        kept = self.task('tasks_outcome_report', {'task_id': 'abc234', 'outcome_id': 'out333', 'label': 'verified'}, task)
        self.assertEqual(kept, {'id': 'abc234', 'revision': 9, 'status': 'working', 'title': 'Print', 'project_id': 'proj23',
                                'outcomes_settled': 2, 'outcomes': [
                                    {'id': 'out333', 'revision': 3, 'state': 'satisfied', 'evidence_id': 'evid23'},
                                    {'id': 'out222', 'revision': 3, 'state': 'open'},
                                    {'id': 'out444', 'revision': 3, 'state': 'blocked', 'warning': 'No paper'}]})

    def test_a_card_keeps_its_ids_notices_and_the_block_chat_reads(self):
        news = {'notification': 'The owner was notified', 'user_input': {'title': 'Which paper?', 'tabs': 1}, 'timeline': 'Project "Shop"'}
        kept = receipt('signoffs_input_create', {'form': {'title': 'Which paper?'}, 'source': {'type': 'task', 'id': 'abc234'}}, {
            'signoff': {'id': 'card23', 'title': 'Which paper?', 'state': 'pending', 'review_scope': {'kind': 'project', 'project_id': 'proj23'}},
            'link': {'id': 'link23', 'revision': 1, 'signoff_id': 'card23',
                     'source': {'type': 'task', 'id': 'abc234', 'project_id': 'proj23'}}, **news}, receipt_id='rec234')
        self.assertEqual(kept, {'status': 'ok', 'receipt_id': 'rec234', 'data': {
            'signoff': {'id': 'card23', 'state': 'pending', 'review_scope': {'kind': 'project', 'project_id': 'proj23'}},
            'link': {'id': 'link23', 'revision': 1}, **news}})

    def test_a_table_keeps_a_column_the_service_changed(self):
        sent = [{'id': 'price', 'name': 'Price', 'type': 'number'}]
        table = {'id': 'tab234', 'revision': 1, 'title': 'Prices', 'created_by': 'agent2'}
        arguments = {'title': 'Prices', 'columns': sent}
        self.assertEqual(receipt('tables_create', arguments, {'table': {**table, 'columns': sent}, 'job_id': 'job234'})['data'],
                         {'table': {'id': 'tab234', 'revision': 1}, 'job_id': 'job234'})
        for changed in ({**sent[0], 'type': 'text'}, {**sent[0], 'required': True}):
            self.assertEqual(receipt('tables_create', arguments, {'table': {**table, 'columns': [changed]}})['data']['table']['columns'],
                             [changed])

    def test_other_tools_pass_unchanged(self):
        for operation in ('agents_message_send', 'request_user_input', 'content_add', 'x_account_post', 'schedules_message_set',
                          'an_extension_tool'):
            value = {'status': 'ok', 'data': {'message': {'id': 'msg234', 'text': 'Hello'}, 'schedule': {'when': 'daily'}, 'note': 'x'}}
            call = lean.Call(None, 'agent', 'conversation', operation, {'text': 'Hello'})
            self.assertIs(lean.writes.shape(call, value), value)


if __name__ == '__main__':
    unittest.main()
