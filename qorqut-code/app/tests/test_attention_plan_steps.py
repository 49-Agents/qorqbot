"""Board reminders no longer render a separate focus or plan-step projection."""
from pathlib import Path
import unittest

import qorqut_agentic
from qorqut_agentic.behavior import attention
from qorqut_agentic.behavior.instructions import from_catalog

CATALOG = Path(qorqut_agentic.__file__).parent / 'resources/defaults/operations/runtime-instructions'
TASK = {'id': 'task-1', 'project_id': None, 'title': 'Make the offer', 'status': 'working', 'workers': [],
        'workers_omitted': 0, 'user_needed': False}


class BoardPromptTests(unittest.TestCase):
    def setUp(self):
        self.instructions = from_catalog(lambda name: (CATALOG / name).read_text())

    def test_board_rendering_uses_candidates_and_ignores_removed_focus_fields(self):
        snapshot = {'candidates': [TASK], 'parked': [], 'board_more': 0, 'more': False, 'team': None,
                    'focus': {'type': 'task', 'id': 'old'}, 'plan_step': 'legacy step'}
        text = attention.render('board_normal', snapshot, instructions=self.instructions)
        self.assertIn('Make the offer', text)
        self.assertNotIn('todo_focus', text)
        self.assertNotIn('plan_step', text)
        self.assertNotIn('legacy step', text)


if __name__ == '__main__':
    unittest.main()
