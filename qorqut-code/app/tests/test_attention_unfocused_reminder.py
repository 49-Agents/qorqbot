"""Board reminders describe Todo and do not ask an agent to set a focus pointer."""
import unittest
from pathlib import Path

import qorqut_agentic
from qorqut_agentic.behavior import attention
from qorqut_agentic.behavior.instructions import from_catalog

CATALOG = Path(qorqut_agentic.__file__).parent / 'resources/defaults/operations/runtime-instructions'
TASK = {'id': 'task-1', 'project_id': None, 'title': 'Example task', 'status': 'working', 'workers': [],
        'workers_omitted': 0, 'user_needed': False}


class BoardReminderTest(unittest.TestCase):
    def setUp(self):
        self.instructions = from_catalog(lambda name: (CATALOG / name).read_text())

    def snapshot(self, *, candidates=None):
        return {'candidates': [TASK] if candidates is None else candidates, 'parked': [], 'board_more': 0, 'more': False,
                'team': None}

    def test_board_reminders_render_board_data_for_normal_and_reassess_modes(self):
        for kind in ('board_normal', 'board_reassess'):
            with self.subTest(kind=kind):
                text = attention.render(kind, self.snapshot(), instructions=self.instructions)
                self.assertIn('Todo snapshot', text)
                self.assertIn('Example task', text)
                self.assertNotIn('todo_focus', text)
                self.assertNotIn('attention_focus_', text)
                self.assertNotIn('attention-continue', text)

    def test_an_unavailable_board_keeps_its_unavailable_message_without_focus_instructions(self):
        text = attention.render('board_normal', None, instructions=self.instructions)
        self.assertIn('Todo snapshot unavailable', text)
        self.assertNotIn('todo_focus', text)
        self.assertNotIn('attention_focus_', text)


if __name__ == '__main__':
    unittest.main()
