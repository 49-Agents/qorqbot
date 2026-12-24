"""The receipt of a recorded Action asks the coordinator to check the item, and what is below it, for stale work.

The fixture is the one that builds a coordinator caller (``test_task_closure_actions``), with the Action operations of the
coordinator's own ``actions_record`` over it and the MCP transport's single-call path around both.
"""
import asyncio
from types import SimpleNamespace as NS
import unittest
from uuid import uuid4

from qorqut_operations.actions.operations import ActionOperations
from qorqut_context.integration.queue.queue import admit_action_revision

from qorqut.transport import mcp

from test_task_closure_actions import Caller, Harness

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

    def test_the_coordinator_recording_an_action_is_asked_to_check_the_item(self):
        task = self.task(self.alpha, title='Order the new office chairs')
        self.task(self.alpha, title='Ask the warehouse', parent_id=task['id'])
        recorded = self.send(self.lead, 'actions_record', {'text': TEXT, 'task_id': task['id']})
        self.assertEqual(recorded['status'], 'ok', recorded)
        self.assertEqual(recorded['data']['check_stale'],
                         'You recorded an Action on Task "Order the new office chairs". Check now whether this Task or any '
                         'open subtask below it is stale under it: no longer needed, or going against it. Close or change '
                         'those. Open subtasks below it now: 1.')
        # Without a Task the line names the Action's Project, and with neither it names Global.
        project = self.send(self.lead, 'actions_record', {'text': TEXT, 'category': 'project-operational',
                                                          'project_ids': [self.alpha]})
        self.assertEqual(project['status'], 'ok', project)
        self.assertTrue(project['data']['check_stale'].startswith('You recorded an Action on Project "Alpha".'))
        self.assertIn('Open items below it now: 2 Tasks.', project['data']['check_stale'])
        general = self.send(self.lead, 'actions_record', {'text': TEXT, 'category': 'global-operational'})
        self.assertTrue(general['data']['check_stale'].startswith('You recorded an Action in Global.'))
        self.assertIn('Open Global Tasks now: 0.', general['data']['check_stale'])

    def test_another_agent_recording_an_action_is_told_nothing(self):
        task = self.task(self.alpha)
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