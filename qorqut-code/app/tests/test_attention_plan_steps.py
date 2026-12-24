"""Reminders know a delegated Task's plan: the worker's step in hand, and the steps that wait for the coordinator."""
from pathlib import Path
from types import SimpleNamespace as NS
import unittest

import qorqut_agentic
from qorqut.agents.attention_delivery import AttentionRuntime
from qorqut_agentic.behavior import attention
from qorqut_agentic.behavior.instructions import from_catalog

from test_single_source import Fixture

CATALOG = Path(qorqut_agentic.__file__).parent / 'resources/defaults/operations/runtime-instructions'
TASK = {'id': 'task-1', 'project_id': None, 'title': 'Make the offer', 'status': 'working', 'workers': [],
        'workers_omitted': 0, 'user_needed': False}
FOCUS = {'type': 'task', 'id': 'task-1', 'project_id': None}
LATER = '2099-01-01T00:00:00.000000Z'


def instructions():
    return from_catalog(lambda name: (CATALOG / name).read_text())


class PlanStepTextTests(unittest.TestCase):
    def setUp(self):
        self.instructions = instructions()

    def text(self, step=None, team=None, **extra):
        snapshot = {'focus': FOCUS, 'focused_for': '10m', 'work': TASK, 'next_step': 'Next', 'intent': '', 'candidates': [],
                    'more': False, 'team': team, **({'plan_step': step} if step is not None else {}), **extra}
        return attention.render('focus', snapshot, instructions=self.instructions)

    def test_a_task_without_a_plan_renders_as_before(self):
        plain = self.text()
        self.assertEqual(plain, self.text(plan_step=None))
        self.assertEqual(plain, self.text({'position': 'step 2 of 3', 'id': 's2', 'text': 'Agree the price'}))
        self.assertNotIn('Plan step', plain)
        self.assertEqual(plain, '\n'.join([
            self.instructions.render('attention-focus') + self.instructions.render('attention-continue'), '',
            self.instructions.render('attention-data'), 'todo_focus: ' + attention.quote(FOCUS) + '; focused for: 10m',
            'Work task: ' + attention.quote(TASK), 'Next step: "Next"',
            self.instructions.render('attention-candidates', COUNT='5') + self.instructions.render('attention-empty'),
            self.instructions.render('attention-more')]))


class PlanSnapshotTests(Fixture):
    def setUp(self):
        super().setUp()
        self.reminders = AttentionRuntime(NS(application=self.app))

    def ref(self, task):
        return {'type': 'task', 'id': task['id'], 'project_id': None}

    def snapshot(self, agent, task):
        state = {'work_task_json': self.ref(task), 'focus_started_at': None, 'intent': ''}
        with self.db.read() as uow:
            return self.reminders._snapshot(uow, agent, state, self.ref(task))

    def test_a_task_snapshot_has_no_plan_step_and_team_has_no_awaiting(self):
        task = self.task(self.lead, 'Quick one')
        self.ok(self.update(self.lead, task, {'worker_ids': [self.worker]}))
        snapshot = self.snapshot(self.worker, task)
        self.assertNotIn('plan_step', snapshot)
        self.assertNotIn('Plan step', attention.render('focus', snapshot, instructions=instructions()))
        with self.db.read() as uow:
            team = self.attention.team(uow, self.lead, LATER)
        self.assertEqual(team, {'available': [], 'stalled': [], 'stalled_count': 0, 'blocked': [], 'blocked_count': 0})


if __name__ == '__main__':
    unittest.main()
