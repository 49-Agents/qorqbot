"""What an experience extraction reads besides the Trace: the two tool-call reports."""
from types import SimpleNamespace as NS
import unittest

from qorqut_operations.contracts import new_id

from qorqut.native_archive import CaptureError

import test_experience
import test_owner_inputs as inputs

at = inputs.at


class Transcript(inputs.Archive):
    """An archived conversation that also holds tool calls."""

    def record(self, value):
        offset = len(self.records) * 10
        self.records.append(NS(kind='json', value=value, offset=offset, length=10, end=offset + 10))

    def call(self, tool, arguments, when, *, error=None):
        identity = new_id()
        self.record({'type': 'assistant', 'timestamp': when, 'message': {'role': 'assistant', 'content': [
            {'type': 'tool_use', 'id': identity, 'name': tool, 'input': arguments}]}})
        self.record({'type': 'user', 'timestamp': when, 'message': {'role': 'user', 'content': [
            {'type': 'tool_result', 'tool_use_id': identity, 'is_error': error is not None, 'content': error or 'ok'}]}})


class ReportCase(test_experience.ExperienceCase):
    # The fixtures of the owner's-messages tests, borrowed without bringing their tests into this module.
    turn, said, write, stamp_thread = (getattr(inputs.OwnerInputsTests, name) for name in ('turn', 'said', 'write', 'stamp_thread'))
    session = staticmethod(inputs.OwnerInputsTests.session)

    def setUp(self):
        super().setUp()
        self.runtime.native_chat.indexer.archive = self.archive
        self.write('DROP TRIGGER owner_conversation_messages_no_update', ())
        for identity, name in ((self.lead, 'Ordubashy'), (self.worker, 'Atlas')):
            self.write('UPDATE principals SET display_name=? WHERE id=?', (name, identity))
        # One extraction run over a period that holds the fixed times below and whatever is written now.
        self.run_id = new_id()
        self.write("INSERT INTO experience_runs(id,kind,state,slot,window_start,window_end,agent_id,attempts,queued_at,started_at) "
                   "VALUES(?,'extraction','running',?,?,?,?,1,?,?)",
                   (self.run_id, at(23), '2026-11-12T00:00:00.000000Z', '2100-01-01T00:00:00.000000Z', self.applier.principal_id,
                    at(23), at(23)))

    def archive(self, profile):
        if profile['agent_id'] not in self.archives:
            raise CaptureError('unavailable', 'The archive of this conversation is not there')
        return self.archives[profile['agent_id']]


class ToolReportAccessTests(ReportCase):
    def test_the_tool_reports_are_the_learning_appliers_alone_and_belong_to_an_extraction(self):
        for ctx in (self.runtime.owner, self.runtime.coordinator, self.runtime.worker):
            for tool in ('experience_tool_problems', 'experience_tool_patterns'):
                self.refused(tool, {'run_id': self.run_id}, ctx=ctx, code='forbidden')
        self.refused('experience_tool_problems', {'run_id': 'missing'}, code='not_found')
        self.write("UPDATE experience_runs SET kind='review', slot='x' WHERE id=?", (self.run_id,))
        self.refused('experience_tool_problems', {'run_id': self.run_id}, says='experience extraction run')


class ToolReportTests(ReportCase):
    def conversation(self, agent):
        self.archives[agent] = archive = Transcript()
        with self.runtime.database.transaction() as uow:
            self.session(uow.connection, agent)
        return archive

    def test_failed_calls_are_grouped_by_what_the_error_says_and_repeats_are_listed(self):
        atlas, lead = self.conversation(self.worker), self.conversation(self.lead)
        atlas.call('Bash', {'command': 'jq .name package.json'}, at(9), error='bash: jq: command not found')
        atlas.call('Bash', {'command': 'jq .version package.json'}, at(9, 1), error='bash: jq: command not found')
        atlas.call('Bash', {'command': 'cat package.json'}, at(9, 2))
        lead.call('Bash', {'command': 'jq . a.json'}, at(10), error='bash: jq: command not found')
        lead.call('tasks_get', {'task_id': 'T1'}, at(10, 1), error='Task does not exist')
        for minute in (5, 6, 7):
            lead.call('tasks_list', {'scope': 'global'}, at(10, minute))
        lead.call('Bash', {'command': 'jq . old.json'}, '2026-11-01T10:00:00.000000Z', error='bash: jq: command not found')   # before the period
        report = self.ok('experience_tool_problems', {'run_id': self.run_id})
        self.assertEqual((report['conversations_read'], report['calls'], report['failed_calls'], report['groups_total']), (2, 8, 4, 2))
        self.assertEqual(report['failed_calls_by_agent'], {'Atlas': 2, 'Ordubashy': 2})
        first, second = report['groups']
        self.assertEqual((first['tool'], first['count'], first['agents'], first['sessions'], first['recovered']),
                         ('Bash', 3, ['Atlas', 'Ordubashy'], 2, 2))
        self.assertIn('command not found', first['signature'])
        self.assertEqual((second['tool'], second['count'], second['examples'][0]['error']), ('tasks_get', 1, 'Task does not exist'))
        repeated, = report['repeated_calls']
        self.assertEqual((repeated['agent'], repeated['tool'], repeated['count'], repeated['failed']), ('Ordubashy', 'tasks_list', 3, 0))
        self.assertEqual(report['gaps'], [])

    def test_repeated_sequences_of_calls_are_counted_across_conversations(self):
        atlas, lead = self.conversation(self.worker), self.conversation(self.lead)
        for archive, minutes in ((atlas, (1, 5)), (lead, (9,))):
            for minute in minutes:
                archive.call('tables_get', {'table_id': f't{minute}'}, at(9, minute))
                archive.call('tables_rows_list', {'table_id': f't{minute}'}, at(9, minute))
                archive.call('tables_row_update', {'table_id': f't{minute}', 'row': 1}, at(9, minute))
                archive.add(f'Next one ({minute}).', new_id())      # the owner speaks: the next calls are another piece of work
        report = self.ok('experience_tool_patterns', {'run_id': self.run_id})
        # The same sequence is counted twice: by the tools' names and by what each call does to what.
        by_name, = (found for found in report['patterns'] if found['projection'] == 'tool')
        by_shape, = (found for found in report['patterns'] if found['projection'] == 'shape')
        self.assertEqual((by_name['sequence'], by_name['occurrences'], by_name['sessions'], by_name['agents']),
                         (['tables_get', 'tables_rows_list', 'tables_row_update'], 3, 2, ['Atlas', 'Ordubashy']))
        self.assertEqual((by_shape['sequence'], by_shape['occurrences']), (['read:table_id', 'list:table_id', 'edit:row,table_id'], 3))
        self.assertEqual((report['conversations_read'], report['calls']), (2, 9))

    def test_a_conversation_that_cannot_be_read_is_named_as_a_gap(self):
        self.conversation(self.worker).call('Bash', {'command': 'true'}, at(9))
        with self.runtime.database.transaction() as uow:
            self.session(uow.connection, self.lead)       # captured, but its archive is not there
        report = self.ok('experience_tool_problems', {'run_id': self.run_id})
        self.assertEqual((report['conversations_read'], [(gap['code'], gap['agent'], gap['count']) for gap in report['gaps']]),
                         (1, [('conversation_unreadable', 'Ordubashy', 1)]))


if __name__ == '__main__':
    unittest.main()
