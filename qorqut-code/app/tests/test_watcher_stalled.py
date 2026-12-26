"""``watcher_stalled_list``: which Tasks are stalled and which of them a run names, on real Signoffs and source links.

Synthetic owner data only. Task rows are written directly so that each one's times are chosen.
"""
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
import time
from types import SimpleNamespace as NS
import unittest

from qorqut_operations.application.registry import OperationRegistry
from qorqut_operations.contracts import InvocationContext, Principal, new_id, plain

from qorqut.watcher.operations import Watcher
from qorqut.watcher.stalled import Stalled

import test_signoff_sources as fixture


def text(moment):
    return moment.isoformat(timespec='microseconds').replace('+00:00', 'Z')


class StalledTests(unittest.TestCase):
    invoke = fixture.SignoffSourceTests.invoke
    create = fixture.SignoffSourceTests.create
    answer = fixture.SignoffSourceTests.answer

    def setUp(self):
        fixture.SignoffSourceTests.setUp(self)
        self.now = datetime.now(timezone.utc)
        self.old = self.now - timedelta(days=10)
        self.sql('UPDATE tasks SET archived=1')                    # the fixture's own two
        self.agent = new_id()
        with self.db.transaction() as uow:
            uow.repository('principals').insert({'id': self.agent, 'kind': 'agent', 'display_name': 'Watcher'})
            uow.repository('agent_profiles', project_id=None).insert({
                'agent_id': self.agent, 'principal_id': self.agent, 'name': 'watcher', 'workspace': '/watcher',
                'status': 'active', 'profile_json': {'name': 'watcher', 'status': 'active', 'role': {'id': 'watcher'},
                                                     'scope': {'kind': 'ecosystem', 'project_id': None,
                                                               'global_capabilities': ['read_global_context']}}})
        self.watcher = InvocationContext(Principal(self.agent, 'agent'), source='mcp', profile_revision=1,
                                         allowed_project_ids=frozenset({self.project}),
                                         global_capabilities=frozenset({'read_global_context'}))
        self.stalled = Stalled(NS(application=self.app, signoffs=self.signoffs), zone='UTC')

    # ----- fixtures ------------------------------------------------------------------------------------------------

    def sql(self, statement, *parameters):
        with self.db.transaction() as uow:
            uow.connection.execute(statement, parameters)

    def task(self, identity, *, changed=None, project=None, **columns):
        at = text(changed or self.old)
        row = {'project_id': project, 'id': identity, 'title': identity, 'status': 'open', 'created_by': self.owner,
               'created_at': at, 'updated_at': at, **columns}
        self.sql(f'INSERT INTO tasks({",".join(row)}) VALUES({",".join("?" for _ in row)})', *row.values())
        return identity

    def outcome(self, task_id, key, next_actor):
        self.sql('INSERT INTO task_outcomes(id,task_id,outcome_key,description,source_ref,evidence_key,evidence_requirement,'
                 "next_actor_id,next_check_at,created_by,created_at,updated_at) VALUES(?,?,?,'Result','ref','key','Proof',?,"
                 '?,?,?,?)', new_id(), task_id, key, next_actor, text(self.now), self.owner, text(self.old), text(self.old))

    def card(self, task_id):
        """A pending question that the Task waits on, last changed long ago."""
        source = {'type': 'task', 'id': task_id, 'project_id': None}
        signoff = self.create(key=task_id, source=source)['signoff']
        self.sql('UPDATE signoffs SET updated_at=? WHERE id=?', text(self.old), signoff['id'])
        return signoff

    def reading(self, call, *args, ctx=None):
        with self.db.read() as uow:
            return call(ctx or self.watcher, uow, *args)

    def why(self, identity, now=None, ctx=None):
        return self.reading(self.stalled.why_not, identity, now or self.now, ctx=ctx)

    def listed(self, now=None):
        return {task.id for task in self.reading(self.stalled.all, now or self.now)}

    # ----- which Tasks ---------------------------------------------------------------------------------------------

    def test_each_exclusion(self):
        day = timedelta(days=1)
        recent = self.now - timedelta(hours=1)
        self.task('quiet')
        self.task('closed', status='done')
        self.task('archived', archived=1)
        self.task('snoozed', snoozed_until=text(self.now + day))
        self.task('woken', snoozed_until=text(self.now - day))
        self.task('fresh', changed=self.now - timedelta(hours=23))
        self.task('mine', worker_ids_json=json.dumps([self.owner]))
        self.task('shared', worker_ids_json=json.dumps([self.owner, self.agent]))
        self.task('asked')
        card = self.card('asked')
        self.task('answered')
        answered = self.card('answered')
        self.answer(answered)
        self.sql('UPDATE signoffs SET updated_at=? WHERE id=?', text(self.old), answered['id'])
        self.task('commented')
        self.sql("INSERT INTO thread_messages(project_id,id,item_type,item_id,body,author_id,recorder_id,created_at) "
                 "VALUES(NULL,?,'task','commented','Still on it',?,?,?)", new_id(), self.owner, self.owner, text(recent))
        self.task('filed')
        self.sql("INSERT INTO timeline_entries(id,item_type,item_id,sequence,action,kind,text,created_by,created_at) "
                 "VALUES(?,'task','filed',1,'add','progress','Sent the draft',?,?)", new_id(), self.owner, text(recent))
        self.task('owner-results')
        self.outcome('owner-results', 'a', self.owner)
        self.task('mixed-results')
        self.outcome('mixed-results', 'a', self.owner)
        self.outcome('mixed-results', 'b', self.agent)
        self.task('not-yet', status='waiting', due=(self.now + day).date().isoformat())
        self.task('date-passed', status='waiting', due=(self.now - day).date().isoformat())
        self.task('parent')
        self.task('child', parent_id='parent')

        self.assertEqual(self.listed(), {'quiet', 'woken', 'shared', 'answered', 'mixed-results', 'date-passed', 'child'})
        self.assertIsNone(self.why('quiet'))
        for identity, reason in (
                ('closed', 'It is closed'), ('archived', 'It is archived'), ('snoozed', 'It is snoozed until'),
                ('fresh', 'It changed at'), ('mine', "owner's own to-do"), ('asked', "owner's answer on card"),
                ('commented', 'It changed at'), ('filed', 'It changed at'), ('owner-results', 'waits for the owner'),
                ('not-yet', 'waiting for its due date'), ('parent', 'sub-Tasks'), ('nothing', 'no such Task')):
            with self.subTest(identity=identity):
                self.assertIn(reason, self.why(identity))
        self.assertNotIn('cannot read', self.why('asked'))
        self.answer(card)
        self.assertIn('It changed at', self.why('asked'))          # the answer itself is a step

    def test_a_report_counts_when_raised_and_never_makes_the_task_wait(self):
        self.task('reported')
        report = self.create(key='report', source=False)['signoff']
        self.sql('INSERT INTO signoff_report_tasks(signoff_id,task_id,created_by,created_at) VALUES(?,?,?,?)',
                 report['id'], 'reported', self.owner, text(self.now))
        self.assertIn('It changed at', self.why('reported', self.now + timedelta(hours=1)))
        # Read much later: the acknowledgement is not a step, and the pending report never held the Task.
        self.sql('UPDATE signoffs SET updated_at=? WHERE id=?', text(self.now + timedelta(hours=20)), report['id'])
        self.assertIsNone(self.why('reported', self.now + timedelta(hours=25)))

    def test_a_task_in_a_project_the_watcher_cannot_read_is_not_listed(self):
        self.task('global')
        self.task('hidden', project=self.project)
        self.assertEqual(self.listed(), {'global', 'hidden'})
        outside = replace(self.watcher, allowed_project_ids=frozenset())
        self.assertEqual([task.id for task in self.reading(self.stalled.all, self.now, ctx=outside)], ['global'])
        self.assertIn('no such Task', self.why('hidden', ctx=outside))

    # ----- which of them a run names -------------------------------------------------------------------------------

    def named(self, end, stalled=None):
        window = {'start': text(end - timedelta(hours=8)), 'end': text(end)}
        return [task.id for task in self.reading((stalled or self.stalled).due, window, end)]

    def test_named_when_it_becomes_stalled_and_every_seventh_day_after(self):
        changed = datetime(2027, 3, 1, 9, tzinfo=timezone.utc)
        self.task('quiet', changed=changed)
        first, hour = changed + timedelta(hours=24), timedelta(hours=1)
        self.assertEqual(self.named(first), ['quiet'])                                # the window's end is inside
        self.assertEqual(self.named(first + 7 * hour), ['quiet'])
        self.assertEqual(self.named(first + 8 * hour), [])                            # its start is not
        self.assertEqual(self.named(first + timedelta(hours=24)), [])
        for weeks in (1, 2):
            self.assertEqual(self.named(first + timedelta(days=7 * weeks) + 3 * hour), ['quiet'])
        self.sql("INSERT INTO thread_messages(project_id,id,item_type,item_id,body,author_id,recorder_id,created_at) "
                 "VALUES(NULL,?,'task','quiet','Picked up',?,?,?)", new_id(), self.owner, self.owner,
                 text(first + timedelta(days=7)))
        self.assertEqual(self.named(first + timedelta(days=7) + 3 * hour), [])

    def test_named_when_its_due_day_ends_for_the_owner(self):
        tokyo = Stalled(self.stalled.runtime, zone='Asia/Tokyo')
        self.task('due', changed=datetime(2027, 3, 1, 9, tzinfo=timezone.utc), due='2027-03-05')
        ends = datetime(2027, 3, 5, 15, tzinfo=timezone.utc)        # midnight in Tokyo
        self.assertEqual(self.named(ends, tokyo), ['due'])
        self.assertEqual(self.named(ends - timedelta(hours=1), tokyo), [])
        self.assertEqual(self.named(ends), [])                      # in UTC that day ends nine hours later

    # ----- the read ------------------------------------------------------------------------------------------------

    def register(self):
        registry = OperationRegistry(self.registry.entries())
        for descriptor in self.registry.installed():
            registry.register(descriptor)
        self.app.registry = registry
        Watcher(NS(application=self.app, registry=registry, signoffs=self.signoffs), runs=NS()).register()
        registry.freeze()
        self.sql('INSERT INTO watcher_runs(id,state,slot,window_start,window_end,agent_id,attempts,queued_at) '
                 "VALUES(?,'queued',?,?,?,?,1,?)", 'run', text(self.now), text(self.now - timedelta(hours=8)),
                 text(self.now), self.agent, text(self.now))

    def test_the_read_orders_caps_and_answers_in_under_a_second(self):
        self.register()
        refused = self.app.invoke(self.watcher, 'watcher_stalled_list', {'scope': 'global'})
        self.assertEqual(refused.error['code'], 'invalid_transition')
        self.sql("UPDATE watcher_runs SET state='running'")
        became_stalled = self.now - timedelta(hours=26)                 # its 24th hour is inside the window
        for number in range(1000):
            self.task(f'long-ago-{number}', changed=self.now - timedelta(days=3))
        for number in range(51):
            self.task(f'new-{number:02}', changed=became_stalled + timedelta(seconds=number))
        self.task('late', project=self.project, changed=became_stalled + timedelta(minutes=30),
                  due=(self.now - timedelta(days=2)).date().isoformat(), worker_ids_json=json.dumps([self.agent]),
                  fields_json=json.dumps({'$task': {'next_step': 'Call the plumber. ' * 20}}))

        started = time.monotonic()
        result = self.app.invoke(self.watcher, 'watcher_stalled_list', {'scope': 'global'})
        took = time.monotonic() - started

        self.assertEqual(result.status, 'ok', result.error)
        answer = plain(result.data)
        self.assertEqual((answer['total'], answer['more'], answer['stalled_now'], len(answer['items'])),
                         (52, True, 1052, 50))
        first, second = answer['items'][:2]
        self.assertEqual((first['title'], first['project'], first['workers'], len(first['next_step'])),
                         ('late', 'Example project', ['Watcher'], 200))
        self.assertEqual((second['title'], second['project'], second['status']), ('new-00', None, 'open'))
        self.assertLess(took, 1)
        self.assertNotEqual(self.app.invoke(self.ctx, 'watcher_stalled_list', {'scope': 'global'}).status, 'ok')


if __name__ == '__main__':
    unittest.main()
