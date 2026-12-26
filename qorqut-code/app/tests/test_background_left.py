"""Background work whose end a Claude Code conversation never heard of, read from transcripts in the client's shapes."""
import json
import tempfile
import unittest
from pathlib import Path

from qorqut.native_chat import background_left


def call(identity, name='Bash', at='2026-12-20T11:00:00.000Z', **arguments):
    return {'type': 'assistant', 'timestamp': at,
            'message': {'content': [{'type': 'tool_use', 'id': 'call-' + identity, 'name': name, 'input': arguments}]}}


def started(identity, output=None, at='2026-12-20T11:00:01.000Z', **result):
    text = f'Command running in background with ID: {identity}.' + (f' Output is being written to: {output}. ' if output else '')
    return {'type': 'user', 'timestamp': at,
            'message': {'content': [{'type': 'tool_result', 'tool_use_id': 'call-' + identity, 'content': text}]},
            'toolUseResult': result or {'backgroundTaskId': identity}}


def command(identity, description, output=None, **result):
    return [call(identity, command='sleep 100', description=description, run_in_background=True),
            started(identity, output, **result)]


def notice(identity, status):
    body = f'<task-id>{identity}</task-id>\n' + (f'<status>{status}</status>\n' if status else '')
    return f'<task-notification>\n{body}<summary>Background command ended</summary>\n</task-notification>'


def queued(identity, status):
    return {'type': 'queue-operation', 'operation': 'enqueue', 'content': notice(identity, status)}


def between_steps(identity, status):
    return {'type': 'attachment', 'attachment': {'type': 'queued_command', 'prompt': notice(identity, status)}}


def own_turn(identity, status):
    return {'type': 'user', 'message': {'role': 'user', 'content': notice(identity, status)}}


def resumed_with(note):
    return {'type': 'attachment', 'attachment': {'type': 'hook_additional_context', 'content': [note, 'other start text']}}


class BackgroundLeftTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.path = str(self.folder / 'conversation.jsonl')

    def write(self, *records):
        Path(self.path).write_text(''.join(json.dumps(record) + '\n' for record in records))

    def output(self, identity):
        (self.folder / (identity + '.output')).write_text('so far')
        return str(self.folder / (identity + '.output'))

    def test_only_ends_that_never_reached_the_conversation_are_told_and_each_says_how_it_ended(self):
        helper = {'isAsync': True, 'agentId': 'helper1', 'description': 'Count the sources', 'outputFile': '/nowhere/helper1.output'}
        self.write(
            *command('heard1', 'Heard between steps'), queued('heard1', 'completed'), between_steps('heard1', 'completed'),
            *command('heard2', 'Heard as a turn of its own'), own_turn('heard2', 'failed'),
            *command('killed', 'Wait for the launch time', self.output('killed'), backgroundTaskId='killed',
                     backgroundOutputPath=self.output('killed')),
            queued('killed', 'killed'),
            *command('silent', 'Watch the deployment', self.output('silent')),       # no notice at all
            between_steps('silent', None),                                           # a notice that says no end
            {'type': 'user', 'message': {'content': [{'type': 'tool_result', 'tool_use_id': 'x',
                                                      'content': notice('silent', 'completed')}]}},   # only quoted
            *command('unsent', 'Run the checks'), queued('unsent', 'completed'),     # ended, never delivered
            *command('broke', 'Build the site'), queued('broke', 'failed'),
            call('helper1', 'Agent', prompt='Count them'), started('helper1', **helper),
            *command('stopped', 'A server it stopped itself'), call('t', 'TaskStop', task_id='stopped'))
        note = background_left.note(self.path)
        self.assertEqual(note.split('\n'), [
            background_left.HEADING,
            '- "Wait for the launch time" (killed), started 2026-12-20 11:00 UTC: stopped without an end; output: killed.output',
            '- "Watch the deployment" (silent), started 2026-12-20 11:00 UTC: stopped without an end; output: silent.output',
            '- "Run the checks" (unsent), started 2026-12-20 11:00 UTC: finished successfully',
            '- "Build the site" (broke), started 2026-12-20 11:00 UTC: failed',
            '- "Count the sources" (helper1), started 2026-12-20 11:00 UTC: stopped without an end',
            f'Output files are in {self.folder}',
            background_left.CHECK])

    def test_it_is_told_once_a_long_list_is_cut_and_a_missing_file_says_nothing(self):
        records = [record for number in range(7) for record in command(f'b{number}', f'Check {number} ' + 'x' * 200)]
        self.write(*records)
        note = background_left.note(self.path, clean=lambda text: text.replace('Check', 'Look at'))
        self.assertEqual(note.count('\n- "Look at '), background_left.SHOWN)
        self.assertIn('"Look at 6 ', note)                                      # the latest are named
        self.assertIn(f'- and 2 started earlier; their starts are in {self.path}', note)
        self.assertNotIn('x' * background_left.NAME_CHARACTERS, note)
        self.assertNotIn('Output files are in', note)
        short = background_left.note(self.path, room=500)
        self.assertLessEqual(len(short), 500)
        self.assertIn(f'and {7 - short.count(chr(10) + "- " + chr(34))} started earlier', short)   # fewer named, the rest counted
        self.assertIn(f'- 7 commands or helpers; their starts are in {self.path}', background_left.note(self.path, room=300))
        # The resumed conversation holds what it was told: not again, but what it starts after that is new.
        self.write(*records, resumed_with(note))
        self.assertEqual(background_left.note(self.path), '')
        self.write(*records, resumed_with(note), *command('later', 'A new check'))
        self.assertEqual(background_left.note(self.path).count('\n- '), 1)

    def test_nothing_is_said_without_background_work_or_a_readable_transcript(self):
        self.write({'type': 'user', 'message': {'content': 'Hello'}}, {'type': 'response_item', 'payload': {}})
        self.assertEqual(background_left.note(self.path), '')
        self.assertEqual(background_left.note(None), '')
        self.assertEqual(background_left.note(str(self.folder / 'absent.jsonl')), '')


if __name__ == '__main__':
    unittest.main()
