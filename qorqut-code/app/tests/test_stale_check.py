"""The receipt of a recorded Action names, for the coordinator, the open work below the item.

The fixture is the one that builds a coordinator caller (``task_harness``), with the Action operations of the
coordinator's own ``actions_record`` over it and the MCP transport's single-call path around both.
"""
import asyncio
from types import SimpleNamespace as NS
import unittest
from uuid import uuid4

from qorqut_operations.actions.operations import ActionOperations
from qorqut_context.integration.queue.queue import admit_action_revision

from qorqut.transport import mcp

from task_harness import Caller, Harness

TEXT = 'Sent the order for chairs to the workshop.'


class StaleCheckTests(Harness):
    def setUp(self):
        super().setUp()
        self.actions = ActionOperations(self.app, self.tasks.note_references(), tasks=self.tasks,
                                        on_revision=admit_action_revision)
        contribution = self.actions.contribution()
        for entry in contribution.entries:
            self.registry.declare(entry)
        for descriptor in contribution.descriptors:
            self.registry.register(descriptor)
        self.runtime = NS(registry=self.registry, application=self.app)
        self.transport = mcp.MCPTransport(self.runtime, None, None, caller=Caller(self.contexts))

    def send(self, who, name, arguments):
        actor = NS(principal=self.contexts[who].principal)
        return asyncio.run(self.transport._single_result(name, {**arguments, 'idempotency_key': str(uuid4())}, actor))

    def named(self, task):
        return self.rows("SELECT id FROM public_ids WHERE kind='task' AND target=?", task['id'])[0]['id']

    def test_the_coordinator_recording_an_action_is_told_the_open_work_below_the_item(self):
        task = self.task(self.alpha, title='Order the new office chairs')
        below = self.task(self.alpha, title='Ask the warehouse', parent_id=task['id'])
        recorded = self.send(self.lead, 'actions_record', {'text': TEXT, 'task_id': task['id']})
        self.assertEqual(recorded['status'], 'ok', recorded)
        self.assertEqual(recorded['data']['check_stale'],
                         'Open subtasks below Task "Order the new office chairs": 1 '
                         f'({self.named(below)}). Close or change what this makes stale.')
        # Without a Task the line names the Action's Project.
        project = self.send(self.lead, 'actions_record', {'text': TEXT, 'category': 'project-operational',
                                                          'project_ids': [self.alpha]})
        self.assertEqual(project['status'], 'ok', project)
        self.assertTrue(project['data']['check_stale'].startswith('Open Tasks in Project "Alpha" and below it: 2 ('),
                        project['data']['check_stale'])

    def test_an_action_with_nothing_open_below_adds_no_line(self):
        task = self.task(self.alpha)
        for arguments in ({'task_id': task['id']}, {'category': 'global-operational'}):
            recorded = self.send(self.lead, 'actions_record', {'text': TEXT, **arguments})
            self.assertEqual(recorded['status'], 'ok', recorded)
            self.assertNotIn('check_stale', recorded['data'], arguments)

    def test_only_the_first_open_tasks_are_named_and_the_rest_counted(self):
        parent = self.task(self.alpha)
        for number in range(7):
            self.task(self.alpha, title=f'Step {number}', parent_id=parent['id'])
        line = self.send(self.lead, 'actions_record', {'text': TEXT, 'task_id': parent['id']})['data']['check_stale']
        self.assertIn(': 7 (', line)
        self.assertIn(', and 2 more: tasks_list)', line)

    def test_another_agent_recording_an_action_is_told_nothing(self):
        task = self.task(self.alpha)
        self.task(self.alpha, parent_id=task['id'])
        for who in (self.worker, self.applier):
            recorded = self.send(who, 'actions_record', {'text': TEXT, 'task_id': task['id']})
            self.assertEqual(recorded['status'], 'ok', recorded)
            self.assertNotIn('check_stale', recorded['data'], who)
        # An agent holding the coordinator's role without being the configured coordinator is told nothing either.
        with self.db.transaction() as uow:
            uow.connection.execute("UPDATE installation SET management_coordinator_id=NULL WHERE id='service'")
        recorded = self.send(self.lead, 'actions_record', {'text': TEXT, 'task_id': task['id']})
        self.assertEqual(recorded['status'], 'ok', recorded)
        self.assertNotIn('check_stale', recorded['data'])


if __name__ == '__main__':
    unittest.main()