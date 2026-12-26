"""Delegated work still open when an upgrade removes delegation becomes Ordubashy's once, whole, on a Task."""
import functools
import json
from pathlib import Path
import sqlite3
from types import SimpleNamespace as NS
import unittest
from unittest import mock

from qorqut.inbox.service import InboxService
from qorqut.instance_paths import InstancePaths
from qorqut.migration import delegation_columns, upgrade
from qorqut_operations.contracts import plain
from qorqut_operations.storage.sqlfunctions import install_sql_functions

import test_single_source as fixture

BEFORE = upgrade.STATES[upgrade.STATES.index(delegation_columns.NAME) - 1]     # the last state that still has the assignments
LONG = {'steps': ['read page %05d' % number for number in range(1500)]}        # longer than one comment


class DelegationHandoverTests(fixture.Fixture):
    def setUp(self):
        super().setUp()
        inbox = InboxService(self.app, NS(related=NS())).register()
        inbox.host.status_counts = lambda *a: {}     # counts of other queues, which this application does not have
        self.linked, self.closed, self.earlier = (self.task(who, title)['id'] for who, title in (
            (self.owner, 'Find suppliers'), (self.lead, 'Register for the tender'), (self.lead, 'Book the hall')))
        self.ok(self.invoke(self.lead, 'tasks_complete', {'task_id': self.closed}))
        self.ok(self.invoke(self.lead, 'tasks_comment', {'task_id': self.earlier, 'text': 'Handed over by the earlier release.'}))
        self.paths = InstancePaths(Path(self.db.path).parent / 'instance', {})
        self.raw = sqlite3.connect(self.db.path, isolation_level=None)
        self.addCleanup(self.raw.close)
        install_sql_functions(self.raw)
        # Every step below walks the same states, which take seconds to compose.
        states = mock.patch.object(upgrade, 'chain', functools.lru_cache(maxsize=None)(upgrade.chain))
        states.start()
        self.addCleanup(states.stop)
        upgrade.revert(self.raw, to=BEFORE)
        self.assignment('Collect three quotes', 'running', links=self.linked, plan={'steps': ['ask', 'compare']},
                        checkpoint={'quotes': ['Alder 1200']}, next_step='Ask Birch for a quote')
        self.assignment('Prepare the bid', 'waiting', links=self.closed, plan={'steps': ['read', 'write']}, next_step='Write the cover page')
        self.assignment('Read the tender\nand list its dates', 'queued', plan=LONG)
        self.assignment('Summarise the contract', 'completed')
        # What the release that stopped the workers left: ended, with an event that names the Task its work is on.
        before = self.assignment('Compare the halls', 'cancelled')
        self.raw.execute("INSERT INTO operational_assignment_events(id,assignment_id,sequence,execution_generation,actor_principal_id,"
                         "event_type,payload_json,created_at) VALUES('earlier',?,1,1,?,'handed_over',?,?)",
                         (before, self.lead, json.dumps({'state': 'running', 'task_id': self.earlier}), fixture.STAMP))

    def assignment(self, objective, state, *, links=None, plan=None, checkpoint=None, next_step=''):
        identity = f"assignment-{self.raw.execute('SELECT count(*) FROM operational_assignments').fetchone()[0]}"
        lease = ('lease', fixture.STAMP) if state == 'running' else (None, None)
        self.raw.execute("INSERT INTO operational_assignments(id,parent_principal_id,objective,scope_json,plan_json,plan_revision,checkpoint_json,"
            "links_json,allowed_operations_json,resource_bounds_json,selected_model,reasoning_effort,max_attempts,state,lease_id,lease_until,"
            "next_step,created_at,updated_at) VALUES(?,?,?,'{}',?,1,?,?,'[]','{}','any','low',1,?,?,?,?,?,?)",
            (identity, self.lead, objective, json.dumps(plan or {}), json.dumps(checkpoint or {}),
             json.dumps({'tasks': [links]} if links else {}), state, *lease, next_step, fixture.STAMP, fixture.STAMP))
        return identity

    def comments(self, task):
        return [note['body'] for note in plain(self.ok(self.invoke(self.lead, 'tasks_notes_list', {'task_id': task})))['notes']]

    def test_open_work_is_on_a_task_of_ordubashy_and_named_in_the_handover(self):
        before = list(self.raw.iterdump())
        planned = upgrade.apply(self.raw, paths=self.paths, dry_run=True)['report']
        self.assertEqual(list(self.raw.iterdump()), before)
        self.assertIn(f'- Collect three quotes (on Task {self.linked})\n- Prepare the bid (on a new Task)\n'
                      '- Read the tender and list its dates (on a new Task)', planned)
        upgrade.apply(self.raw, paths=self.paths)
        self.assertFalse(self.rows("SELECT 1 FROM sqlite_master WHERE name='operational_assignments'"))
        made = dict(self.rows("SELECT title,id FROM tasks WHERE title IN ('Prepare the bid','Read the tender and list its dates')"))
        bid, tender = made['Prepare the bid'], made['Read the tender and list its dates']
        # On the Task it names, or on a new one when that is closed or there is none: open, Ordubashy's, one comment each.
        mine = plain(self.ok(self.invoke(self.lead, 'tasks_list', {'assignee_id': self.lead, 'statuses': ['open']})))['tasks']
        self.assertEqual({task['id'] for task in mine}, {self.linked, bid, tender, self.earlier})
        (said,) = self.comments(self.linked)
        for part in ('Collect three quotes', 'running', '"compare"', '"Alder 1200"', 'Ask Birch for a quote'):
            self.assertIn(part, said)
        (said,) = self.comments(bid)
        self.assertIn('Write the cover page', said)
        whole = ''.join(body.split('\n\n', 1)[1] for body in self.comments(tender))
        self.assertEqual(json.loads(whole.split('**Plan**\n```json\n')[1].split('\n```')[0]), LONG)
        self.assertEqual(self.comments(self.closed), [])
        # Work an earlier release handed over is not handed over again.
        self.assertEqual(self.comments(self.earlier), ['Handed over by the earlier release.'])
        self.assertEqual(self.rows('SELECT count(*) FROM tasks'), [(5,)])
        # The handover names every one, with its Task; the notices outlive the removal, say where the work is, and can be settled.
        (handover,) = self.paths.instance_root.glob('archive/*/HANDOVER.md')
        listed = handover.read_text().split('## Delegated jobs now yours (4)')[1].split('\n## ')[0]
        for objective, task in (('Collect three quotes', self.linked), ('Prepare the bid', bid), ('Compare the halls', self.earlier),
                                ('Read the tender and list its dates', tender)):
            self.assertIn(f'- {objective} (task {task}, ', listed)
        items = plain(self.ok(self.invoke(self.lead, 'inbox_list', {})))['items']
        told = [item for item in items if item['summary'].startswith('Delegated work is yours now')]
        self.assertEqual([(item['source_type'], item['source_id']) for item in told], [('tasks', task) for task in (self.linked, bid, tender)])
        self.ok(self.invoke(self.lead, 'inbox_acknowledge', {'event_ids': [item['id'] for item in told], 'outcome': 'Taken over'}))
        # Again adds nothing.
        before = list(self.raw.iterdump())
        upgrade.apply(self.raw, paths=self.paths)
        self.assertEqual(list(self.raw.iterdump()), before)


if __name__ == '__main__':
    unittest.main()
