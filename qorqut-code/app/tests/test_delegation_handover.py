"""Work still delegated when its workers end becomes Ordubashy's once, whole, on a Task; delegating a Task goes on as before."""
import json
import sqlite3
from types import SimpleNamespace as NS
import unittest

from qorqut.agents.operational_delegation import OperationalDelegation
from qorqut.inbox.service import InboxService
from qorqut.migration import delegation_handover, instruction_receipts, upgrade
from qorqut_operations.contracts import plain
from qorqut_operations.storage.sqlfunctions import install_sql_functions

import test_single_source as fixture

BEFORE = upgrade.STATES[upgrade.STATES.index(instruction_receipts.NAME) - 1]   # the last state whose release ran assignments


class DelegationHandoverTests(fixture.Fixture):
    def setUp(self):
        super().setUp()
        inbox = InboxService(self.app, NS(related=NS())).register()
        inbox.host.status_counts = lambda *a: {}     # counts of other queues, which this application does not have
        self.linked, self.closed = self.task(self.owner, 'Find suppliers'), self.task(self.lead, 'Register for the tender')
        self.ok(self.invoke(self.lead, 'tasks_complete', {'task_id': self.closed['id']}))
        self.store = OperationalDelegation()
        with self.db.transaction() as uow:
            running = self.claimed(uow, 'Collect three quotes', links={'tasks': [self.linked['id']]})
            running = self.checkpoint(uow, running, 'running', checkpoint={'quotes': ['Alder 1200']}, next_step='Ask Birch for a quote')
            self.running = running['id']
            self.announce(uow, self.running, 'recovery')
            # An event the worker had claimed: only it could settle the event while it ran.
            held = self.announce(uow, self.running, 'waiting')
            uow.connection.execute(
                "INSERT INTO operational_event_claims(event_id,assignment_id,execution_generation,state,lease_until,created_at,updated_at) "
                "VALUES(?,?,?,'claimed',?,?,?)", (held, self.running, running['execution_generation'], running['lease_until'],
                                                  fixture.STAMP, fixture.STAMP))
            done = self.checkpoint(uow, self.claimed(uow, 'Summarise the contract'), 'completed', checkpoint={}, result={'summary': 'Two pages'})
            self.done = done['id']
            self.long = {'steps': ['read page %05d' % number for number in range(1500)]}
            self.waiting = self.store.create(uow, parent_principal_id=self.lead, project_id=None, objective='Read the tender\nand list its dates',
                                             plan=self.long, scope={'kind': 'global', 'allowed_project_ids': []}, allowed_operations=[],
                                             links={'tasks': [self.closed['id']]})['id']
            self.announce(uow, self.done, 'completed')

    def claimed(self, uow, objective, **extra):
        made = self.store.create(uow, parent_principal_id=self.lead, project_id=None, objective=objective, plan={'steps': ['ask', 'compare']},
                                 scope={'kind': 'global', 'allowed_project_ids': []}, allowed_operations=[], **extra)
        return self.store.claim(uow, made['id'], actor_principal_id=self.lead, dispatcher_ready=True)

    def checkpoint(self, uow, row, state, **values):
        return self.store.checkpoint(uow, row['id'], actor_principal_id=self.lead, generation=row['execution_generation'],
                                     lease_id=row['lease_id'], expected_revision=row['revision'], state=state, **values)

    def announce(self, uow, assignment, kind):
        event = uow.connection.execute('INSERT INTO inbox_events(source_type,source_id,event_type,summary,created_at) VALUES(?,?,?,?,?)',
                                       ('operational_assignments', assignment, kind, 'Delegated assignment ' + kind, fixture.STAMP)).lastrowid
        uow.connection.execute('INSERT INTO inbox_deliveries(agent_id,event_id) VALUES(?,?)', (self.lead, event))
        return event

    def raw(self):
        connection = sqlite3.connect(self.db.path, isolation_level=None)
        self.addCleanup(connection.close)
        install_sql_functions(connection)
        return connection

    def inbox(self, who):
        return plain(self.ok(self.invoke(who, 'inbox_list', {})))['items']

    def comments(self, task):
        return plain(self.ok(self.invoke(self.lead, 'tasks_notes_list', {'task_id': task})))['notes']

    def test_open_work_becomes_a_task_of_ordubashy_once_and_every_notice_can_be_acknowledged(self):
        # The store as the last release that ran assignments left it, taken through this release's upgrade.
        connection = self.raw()
        upgrade.revert(connection, to=BEFORE)
        upgrade.apply(connection)
        items = self.inbox(self.lead)
        # The earlier notices, the one the worker held and the completed work's among them, then one for each open assignment.
        self.assertEqual([(item['source_id'], item['event_type']) for item in items],
                         [(self.running, 'recovery'), (self.running, 'waiting'), (self.done, 'completed'),
                          (self.running, 'handed_over'), (self.waiting, 'handed_over')])
        self.assertEqual(self.rows('SELECT DISTINCT state FROM operational_assignments ORDER BY state'), [('cancelled',), ('completed',)])
        # Before any notice is read, the work is on the Task it names: open, Ordubashy's, with all the next worker would have had.
        self.assertIn(f"comment on Task {self.linked['id']}", items[3]['summary'][:200])     # as much as a list may show of it
        (said,) = self.comments(self.linked['id'])
        for part in ('Collect three quotes', 'running', '"compare"', '"Alder 1200"', 'Ask Birch for a quote', self.linked['id']):
            self.assertIn(part, said['body'])
        # The other names only a closed Task, so it has a new one; its plan is longer than one comment.
        (made,) = self.rows("SELECT id,title FROM tasks WHERE title LIKE 'Read the tender%'")
        self.assertEqual(made[1], 'Read the tender and list its dates')
        self.assertIn(f'comment on Task {made[0]}', items[4]['summary'][:200])
        whole = ''.join(message['body'].split('\n\n', 1)[1] for message in self.comments(made[0]))
        self.assertEqual(json.loads(whole.split('**Plan**\n```json\n')[1].split('\n```')[0]), self.long)
        mine = plain(self.ok(self.invoke(self.lead, 'tasks_list', {'assignee_id': self.lead, 'statuses': ['open']})))['tasks']
        self.assertEqual({task['id']: task['status'] for task in mine}, {self.linked['id']: 'open', made[0]: 'open'})
        self.assertEqual(self.comments(self.closed['id']), [])
        # Handed over once: again adds nothing, and nothing but the notices was announced.
        before = list(connection.iterdump())
        self.assertEqual(delegation_handover.run(connection), 0)
        self.assertEqual(list(connection.iterdump()), before)
        self.ok(self.invoke(self.lead, 'inbox_acknowledge', {'event_ids': [item['id'] for item in items], 'outcome': 'Taken over'}))
        self.assertEqual(self.inbox(self.lead), [])

    def test_a_task_is_still_delegated_to_a_permanent_worker(self):
        self.assertEqual(delegation_handover.run(self.raw()), 2)
        task = self.ok(self.invoke(self.lead, 'tasks_delegate', {'task_id': self.linked['id'], 'worker_id': self.worker,
                                                                 'brief': 'Ask Birch too.'}))['task']
        self.assertEqual(list(task['worker_ids']), [self.worker])
        self.assertEqual(self.board(self.worker), [self.linked['id']])
        told = [item for item in self.inbox(self.worker) if item['source_type'] == 'tasks' and item['source_id'] == self.linked['id']]
        self.assertTrue(told)
        self.ok(self.invoke(self.worker, 'inbox_acknowledge', {'event_ids': [item['id'] for item in told]}))
        self.assertEqual(self.inbox(self.worker), [])


if __name__ == '__main__':
    unittest.main()
