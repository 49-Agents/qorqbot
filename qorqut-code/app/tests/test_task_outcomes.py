"""Real Application writes, SQL backstops, crash/restart checkpoints; no providers."""
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import sqlite3
from types import SimpleNamespace as NS
from uuid import uuid4

from qorqut_operations.application.plans import PlanBuilder, apply_records
from qorqut_operations.contracts import DomainError
from qorqut_operations.projects.archive import ProjectArchive
from qorqut_operations.storage.database import Database
from qorqut_operations.tasks.outcomes import UNDELIVERED, read_items, reconcile_outcomes, record_verified
from qorqut_operations.tasks.writes import TaskWrites
from task_harness import Harness

FUTURE = '2099-01-01T00:00:00Z'


class OutcomeTests(Harness):
    def add(self, task, key='billing', who=None, **extra):
        args = dict(task_id=task['id'], outcome_key=key, description='Verify ' + key,
                    source_ref='submission:owner-1/clause:' + key, evidence_key='provider:' + key + '/v1',
                    evidence_requirement='Read back the exact stored ' + key, next_actor_id=self.worker,
                    next_check_at=FUTURE, due='2098-12-31')
        args.update(extra)
        result = self.invoke(who or self.lead, 'tasks_outcome_add', args, task['project_id'])
        updated = self.ok(result)
        return next(o for o in updated['outcomes'] if o['outcome_key'] == key)

    def outcome(self, task, identity):
        updated = self.ok(self.invoke(self.owner, 'tasks_get', {'task_id': task['id']}, task['project_id']))
        return next(o for o in updated['outcomes'] if o['id'] == identity)

    def decide(self, task, outcome, decision, who=None, **extra):
        return self.invoke(who or self.owner, 'tasks_outcome_decide', dict(task_id=task['id'], outcome_id=outcome['id'],
            expected_outcome_revision=outcome['revision'], decision=decision, reason='Owner explicitly ' + decision + 's this result',
            **extra), task['project_id'])

    def report(self, task, outcome, who=None, **extra):
        args = dict(task_id=task['id'], outcome_id=outcome['id'], expected_outcome_revision=outcome['revision'],
                    evidence_key=outcome['evidence_key'], reference='Job accepted; actual provider state not confirmed',
                    label='worker_reported', next_actor_id=self.worker, next_check_at=FUTURE)
        args.update(extra)
        return self.invoke(who or self.worker, 'tasks_outcome_report', args, task['project_id'])

    def denied(self, result):
        self.assertNotEqual(result.status, 'ok', result.to_dict())

    def verify(self, outcome, **extra):
        with self.db.transaction() as uow:
            return record_verified(uow, outcome_id=outcome['id'], expected_revision=outcome['revision'],
                evidence_key=extra.get('evidence_key', outcome['evidence_key']), reference='provider-readback:exact-receipt',
                recorded_by=self.lead)

    def test_stable_intake_key_reuses_item_and_conflicting_definition_is_rejected(self):
        task = self.task(None)
        item = self.add(task)
        self.assertEqual(self.add(task)['id'], item['id'])
        result = self.invoke(self.lead, 'tasks_outcome_add', dict(task_id=task['id'], outcome_key='billing',
            description='A different request', source_ref='submission:owner-1/clause:billing', evidence_key=item['evidence_key'],
            evidence_requirement=item['evidence_requirement'], next_actor_id=self.worker, next_check_at=FUTURE), None)
        self.denied(result)
        self.assertEqual(len(self.rows('SELECT id FROM task_outcomes')), 1)

    def test_worker_report_and_applied_card_do_not_complete_schedule(self):
        task = self.task(self.alpha)
        item = self.add(task, 'schedule')
        self.ok(self.report(task, item, reference='signoff:applied'))
        current = self.outcome(task, item['id'])
        self.assertEqual((current['state'], current['evidence_label']), ('open', 'worker_reported'))
        self.denied(self.close(self.worker, task))
        self.assertEqual(self.ok(self.invoke(self.owner, 'tasks_get', {'task_id': task['id']}, self.alpha))['status'], 'open')

    def test_partial_payment_does_not_hide_billing_switch(self):
        task = self.task(self.alpha)
        paid, billing = self.add(task, 'payment'), self.add(task)
        self.verify(paid)
        self.denied(self.close(self.worker, task))
        self.assertEqual(self.outcome(task, paid['id'])['state'], 'satisfied')
        self.assertEqual(self.outcome(task, billing['id'])['state'], 'open')
        self.ok(self.decide(task, billing, 'waive'))
        self.ok(self.close(self.worker, task))
        self.assertEqual(self.outcome(task, billing['id'])['evidence_label'], 'owner_waived')

    def test_unresolved_item_blocks_all_public_hide_paths_for_owner_and_worker(self):
        task = self.task(self.alpha)
        self.add(task)
        parent = self.task(self.alpha, title='Another parent')
        for who in (self.owner, self.worker):
            for changes in ({'status': 'done'}, {'status': 'cancelled'}, {'archived': True},
                            {'task_type': 'story'}, {'parent_id': parent['id']}):
                with self.subTest(who=who, changes=changes):
                    self.denied(self.update(who, task, changes))
        self.assertEqual(self.rows('SELECT status,archived,parent_id FROM tasks WHERE id=?', task['id']),
                         [{'status': 'open', 'archived': 0, 'parent_id': None}])

    def test_parent_cascade_archive_and_generic_parent_closure_cannot_hide_child(self):
        parent = self.task(self.alpha)
        child = self.task(self.alpha, title='Required child', parent_id=parent['id'])
        self.add(child)
        for who in (self.owner, self.worker):
            self.denied(self.close(who, parent, children='close'))
            self.denied(self.update(who, parent, {'archived': True}))
            self.denied(self.update(who, parent, {'status': 'done'}))
        self.assertEqual([r['status'] for r in self.rows('SELECT status FROM tasks')], ['open', 'open'])

    def test_cross_domain_task_writes_are_guarded_in_same_transaction(self):
        task = self.task(None)
        self.add(task)
        with self.assertRaises((DomainError, sqlite3.IntegrityError)):
            with self.db.transaction() as uow:
                builder = PlanBuilder(self.contexts[self.worker], 'handoff_repair', {}, 'Cross-domain write')
                row = uow.repository('tasks', project_id=None).get(task['id'])
                builder.record('tasks', task['id'], row, {'status': 'done'})
                TaskWrites(self.tasks).apply(self.contexts[self.worker], builder.build(), uow)
        self.assertEqual(self.rows('SELECT status FROM tasks WHERE id=?', task['id'])[0]['status'], 'open')

    def test_direct_sql_and_delete_cannot_bypass_guard(self):
        task = self.task(None)
        item = self.add(task)
        statements = [('UPDATE tasks SET status=\'cancelled\' WHERE id=?', task['id']),
                      ('DELETE FROM tasks WHERE id=?', task['id']), ('DELETE FROM task_outcomes WHERE id=?', item['id']),
                      ('UPDATE task_outcomes SET state=\'satisfied\' WHERE id=?', item['id'])]
        for sql, identity in statements:
            with self.assertRaises((DomainError, sqlite3.IntegrityError)):
                with self.db.transaction() as uow:
                    uow.connection.execute(sql, (identity,))

    def test_worker_cannot_confirm_waive_or_forge_verified_label(self):
        task = self.task(None)
        item = self.add(task)
        for decision in ('confirm', 'waive'):
            self.denied(self.decide(task, item, decision, who=self.worker))
        self.denied(self.report(task, item, label='verified'))
        self.denied(self.report(task, item, label='owner_confirmed'))
        self.assertEqual(self.rows('SELECT * FROM task_outcome_evidence'), [])

    def test_recording_agent_marks_its_own_outcome_verified_and_closes(self):
        task = self.task(None)
        item = self.add(task)
        result = self.invoke(self.lead, 'tasks_outcome_report', dict(task_id=task['id'], outcome_id=item['id'],
            expected_outcome_revision=item['revision'], evidence_key=item['evidence_key'],
            reference='Opened the billing page: plan shows Paid', label='verified'), task['project_id'])
        self.ok(result)
        current = self.outcome(task, item['id'])
        self.assertEqual((current['state'], current['evidence_label'], current['next_check_at']), ('satisfied', 'verified', None))
        self.denied(self.invoke(self.lead, 'tasks_outcome_report', dict(task_id=task['id'], outcome_id=item['id'],
            expected_outcome_revision=current['revision'], evidence_key=item['evidence_key'],
            reference='again', label='verified'), task['project_id']))
        self.ok(self.close(self.lead, task))

    def test_report_without_check_time_needs_one_unless_verified(self):
        task = self.task(None)
        item = self.add(task)
        self.denied(self.invoke(self.worker, 'tasks_outcome_report', dict(task_id=task['id'], outcome_id=item['id'],
            expected_outcome_revision=item['revision'], evidence_key=item['evidence_key'],
            reference='started', label='worker_reported'), task['project_id']))

    def test_cross_domain_cannot_mint_evidence(self):
        task = self.task(None)
        item = self.add(task)
        with self.assertRaises(DomainError):
            with self.db.transaction() as uow:
                builder = PlanBuilder(self.contexts[self.worker], 'handoff_repair', {}, 'Forged evidence')
                identity = str(uuid4())
                builder.record('task_outcome_evidence', identity, None, dict(id=identity, outcome_id=item['id'],
                    outcome_revision=item['revision'], evidence_key=item['evidence_key'], label='verified',
                    reference='worker says done', recorded_by=self.worker, created_at=FUTURE), project_id=None)
                apply_records(self.contexts[self.worker], builder.build(), uow)

    def test_proof_must_match_exact_effect_and_revision(self):
        task = self.task(self.alpha)
        item = self.add(task)
        with self.assertRaises(DomainError):
            self.verify(item, evidence_key='provider:wrong-artifact/v1')
        self.ok(self.report(task, item))
        with self.assertRaises(DomainError):
            self.verify(item)
        current = self.outcome(task, item['id'])
        self.verify(current)
        self.ok(self.close(self.worker, task))

    def test_settled_item_cannot_be_reopened_by_old_report_or_task_summary(self):
        task = self.task(None)
        item = self.add(task)
        self.ok(self.decide(task, item, 'confirm'))
        self.ok(self.close(self.owner, task))
        self.denied(self.report(task, item))
        self.denied(self.update(self.worker, task, {'status': 'open'}))
        current = self.outcome(task, item['id'])
        self.denied(self.decide(task, current, 'reopen', who=self.worker, next_actor_id=self.worker, next_check_at=FUTURE))
        self.ok(self.decide(task, current, 'reopen', next_actor_id=self.worker, next_check_at=FUTURE))
        reopened = self.outcome(task, item['id'])
        self.assertEqual((reopened['state'], reopened['evidence_label']), ('open', 'owner_reopened'))
        self.assertEqual(self.rows('SELECT status FROM tasks WHERE id=?', task['id'])[0]['status'], 'open')

    def finished(self, who, parent=None):
        """A closed Task whose one required result ``who`` recorded and verified."""
        task = self.task(None, title='Send the plan ' + uuid4().hex[:6], who=who, **({'parent_id': parent['id']} if parent else {}))
        item = self.add(task, who=who)
        self.ok(self.report(task, item, who=who, label='verified', reference='Read it back'))
        self.ok(self.close(who, task))
        return task, self.outcome(task, item['id'])

    def test_a_wrong_result_and_its_closed_task_reopen_on_a_stated_reason(self):
        parent = self.task(None)
        task, item = self.finished(self.lead, parent)
        self.ok(self.close(self.lead, parent))
        refused = self.update(self.lead, task, {'status': 'open'}).error
        self.assertEqual(refused['code'], 'settled_outcomes')
        self.assertIn('label="reopened"', refused['message'])
        self.assertEqual(self.report(task, item, who=self.lead).error['code'], 'revision_conflict')
        reason = 'It went to the wrong person.'
        again = dict(who=self.lead, label='reopened', reference=reason)
        self.denied(self.report(task, {**item, 'revision': item['revision'] - 1}, **again))
        self.ok(self.report(task, item, **again))
        current = self.outcome(task, item['id'])
        self.assertEqual((current['state'], current['evidence_label'], current['evidence_reference']),
                         ('open', 'unverified', 'Reopened: ' + reason))
        self.assertEqual({row['status'] for row in self.rows('SELECT status FROM tasks')}, {'open'})
        shown = self.invoke(self.owner, 'tasks_notes_list', {'task_id': task['id'], 'audience': 'owner'}, None)
        self.assertEqual([note['body'] for note in shown.data['notes']], ['Reopened: ' + reason])
        self.assertEqual(self.report(task, current, **again).error['code'], 'validation_error')  # it is open already
        self.denied(self.close(self.lead, task))
        self.ok(self.report(task, current, who=self.lead, label='verified', reference='Read back by the right person'))
        self.ok(self.close(self.lead, task))

    def test_who_reopens_a_settled_result(self):
        again = dict(label='reopened', reference='It is not there')
        task, item = self.finished(self.lead)
        self.assertEqual(self.report(task, item, **again).error['code'], 'forbidden')  # neither recorded it nor coordinates
        task, item = self.finished(self.worker)
        self.ok(self.report(task, item, who=self.lead, **again))
        task = self.task(None, title='Pay the invoice')
        item = self.add(task, who=self.lead)
        self.ok(self.decide(task, item, 'confirm'))
        self.ok(self.close(self.lead, task))
        self.assertIn('only the owner', self.report(task, self.outcome(task, item['id']), who=self.lead, **again).error['message'])

    def test_the_store_itself_keeps_an_owner_decision_from_an_agents_report(self):
        task = self.task(None)
        item = self.add(task)
        self.ok(self.decide(task, item, 'confirm'))
        current = self.outcome(task, item['id'])
        with self.assertRaises((DomainError, sqlite3.IntegrityError)):
            with self.db.transaction() as uow:
                uow.repository('task_outcome_evidence').insert(dict(id='e', outcome_id=item['id'], outcome_revision=current['revision'],
                    evidence_key=item['evidence_key'], label='unverified', reference='No', recorded_by=self.lead, created_at=FUTURE))
                uow.repository('task_outcomes').update(item['id'], dict(state='open', evidence_id='e', next_check_at=FUTURE),
                                                       expected_revision=current['revision'])

    def test_explicit_child_reopen_opens_only_necessary_ancestor_containers(self):
        root = self.task(self.alpha, title='Root container')
        middle = self.task(self.alpha, title='Middle container', parent_id=root['id'])
        child = self.task(self.alpha, title='Named child', parent_id=middle['id'])
        sibling = self.task(self.alpha, title='Unrelated sibling', parent_id=middle['id'])
        settled = [(task, self.add(task, key)) for task, key in
                   ((root, 'root'), (middle, 'middle'), (child, 'child'), (sibling, 'sibling'))]
        other_child = self.add(child, 'unrelated-child-outcome')
        settled.append((child, other_child))
        for task, item in settled:
            self.ok(self.decide(task, item, 'confirm'))
        self.ok(self.close(self.owner, root, children='close'))
        self.ok(self.update(self.owner, middle, {'archived': True}))
        self.denied(self.update(self.worker, middle, {'status': 'open'}))
        child_item = self.outcome(child, settled[2][1]['id'])
        self.denied(self.decide(child, child_item, 'reopen', who=self.worker,
                                next_actor_id=self.worker, next_check_at=FUTURE))
        self.ok(self.decide(child, child_item, 'reopen', next_actor_id=self.worker, next_check_at=FUTURE))
        status = {r['id']: (r['status'], r['archived']) for r in self.rows('SELECT id,status,archived FROM tasks')}
        self.assertEqual(status, {root['id']: ('open', 0), middle['id']: ('open', 0), child['id']: ('open', 0),
                                  sibling['id']: ('done', 0)})
        for task, item in settled:
            named = item['id'] == child_item['id']
            current = self.outcome(task, item['id'])
            self.assertEqual((current['state'], current['evidence_label']),
                             ('open', 'owner_reopened') if named else ('satisfied', 'owner_confirmed'))
        self.denied(self.close(self.owner, root, children='close'))

    def test_waiver_is_named_and_preserves_other_required_outcomes(self):
        task = self.task(None)
        one, two = self.add(task, 'one'), self.add(task, 'two')
        self.ok(self.decide(task, one, 'waive'))
        self.assertEqual(self.outcome(task, two['id'])['state'], 'open')
        self.denied(self.close(self.owner, task, status='cancelled'))
        self.assertEqual(self.outcome(task, one['id'])['evidence_label'], 'owner_waived')

    def test_new_connection_wakes_persisted_checkpoint_once_per_due_time(self):
        task = self.task(None)
        item = self.add(task)
        # A process crash loses all Python state, not the persisted checkpoint.
        restarted = Database(self.db.path, assembly=self.db.assembly).open_existing()
        self.addCleanup(restarted.close)
        with restarted.transaction() as uow:
            first = reconcile_outcomes(uow, self.tasks.ports.routing, now=FUTURE)
        self.assertEqual(len(first), 1)
        self.assertIsNotNone(first[0]['event_id'])
        with restarted.transaction() as uow:
            self.assertEqual(reconcile_outcomes(uow, self.tasks.ports.routing, now=FUTURE), [])
        current = self.outcome(task, item['id'])
        # One delivered wake per check time: no back-off re-sends until a new report.
        self.assertEqual((current['due'], current['next_check_at'], current['state']), ('2098-12-31', None, 'open'))
        self.assertIn('new check time', current['blocker'])
        with restarted.transaction() as uow:
            self.assertEqual(reconcile_outcomes(uow, self.tasks.ports.routing, now='2099-02-01T00:00:00Z'), [])
        self.ok(self.report(task, current, next_check_at='2099-03-01T00:00:00Z'))
        with restarted.transaction() as uow:
            self.assertEqual(len(reconcile_outcomes(uow, self.tasks.ports.routing, now='2099-03-01T00:00:00Z')), 1)

    def test_a_reminder_makes_no_reading_stale_but_another_report_does(self):
        task = self.task(None)
        reported, decided = self.add(task, 'reported'), self.add(task, 'decided')
        with self.db.transaction() as uow:
            self.assertEqual(len(reconcile_outcomes(uow, self.tasks.ports.routing, now=FUTURE)), 2)
        later = {'next_check_at': '2099-03-01T00:00:00Z'}
        self.ok(self.report(task, reported, **later))
        self.assertEqual(self.report(task, reported, **later).error['code'], 'revision_conflict')
        self.ok(self.decide(task, decided, 'confirm'))
        with self.db.transaction() as uow:
            self.assertEqual(reconcile_outcomes(uow, self.tasks.ports.routing, now='2099-02-01T00:00:00Z'), [])

    def test_no_delivery_retries_then_surfaces_visible_bounded_blocker(self):
        task = self.task(None)
        item = self.add(task)
        with self.db.transaction() as uow:
            uow.connection.execute('UPDATE agent_profiles SET status=\'inactive\'')
        # Registered eligibility uses profile JSON as well; make every principal inactive.
        with self.db.transaction() as uow:
            uow.connection.execute('UPDATE principals SET active=0 WHERE kind=\'agent\'')
        for at in ('2099-01-01T00:00:00Z', '2099-01-01T01:00:00Z', '2099-01-01T02:00:00Z',
                   '2099-01-01T03:00:00Z', '2099-01-01T04:00:00Z'):
            with self.db.transaction() as uow:
                result = reconcile_outcomes(uow, self.tasks.ports.routing, now=at)
                self.assertIsNone(result[0]['event_id'])
        row = self.rows('SELECT state,blocker,next_check_at,check_attempts FROM task_outcomes WHERE id=?', item['id'])[0]
        self.assertEqual((row['state'], row['next_check_at'], row['check_attempts']), ('blocked', None, 5))
        self.assertIn('no eligible', row['blocker'])
        with self.db.transaction() as uow:
            self.assertEqual(reconcile_outcomes(uow, self.tasks.ports.routing, now='2099-02-01T00:00:00Z'), [])

    def test_a_wake_delivered_after_a_blocked_delivery_reopens_the_outcome(self):
        task = self.task(None)
        item = self.add(task)
        own = self.add(task, 'own', next_check_at='2099-01-01T00:30:00Z')
        self.ok(self.report(task, own, blocker='Vendor has not answered', next_check_at='2099-01-01T00:30:00Z'))

        def activate(active):
            with self.db.transaction() as uow:
                uow.connection.execute("UPDATE agent_profiles SET status=?", ('active' if active else 'inactive',))
                uow.connection.execute("UPDATE principals SET active=? WHERE kind='agent'", (int(active),))
        activate(False)
        with self.db.transaction() as uow:
            result, = reconcile_outcomes(uow, self.tasks.ports.routing, now=FUTURE)
        self.assertIsNone(result['event_id'])
        self.assertEqual(self.outcome(task, item['id'])['state'], 'blocked')
        activate(True)
        with self.db.transaction() as uow:
            for result in reconcile_outcomes(uow, self.tasks.ports.routing, now='2099-01-01T01:00:00Z'):
                self.assertIsNotNone(result['event_id'])
        current = self.outcome(task, item['id'])
        self.assertEqual((current['state'], current['blocker']),
                         ('open', 'Check time passed: record proof or set a new check time'))
        # A blocker somebody recorded is not the delivery's to clear.
        current = self.outcome(task, own['id'])
        self.assertEqual((current['state'], current['blocker']), ('blocked', 'Vendor has not answered'))

    def test_a_reported_blocker_is_kept_through_failed_deliveries(self):
        task = self.task(None)
        item = self.add(task)
        self.ok(self.report(task, item, blocker='Vendor has not answered', next_check_at=FUTURE))

        def activate(active):
            with self.db.transaction() as uow:
                uow.connection.execute("UPDATE agent_profiles SET status=?", ('active' if active else 'inactive',))
                uow.connection.execute("UPDATE principals SET active=? WHERE kind='agent'", (int(active),))

        def check(at):
            with self.db.transaction() as uow:
                result, = reconcile_outcomes(uow, self.tasks.ports.routing, now=at)
            row, = self.rows('SELECT state,blocker FROM task_outcomes WHERE id=?', item['id'])
            return result['event_id'], row['state'], row['blocker']
        activate(False)
        for at in ('2099-01-01T01:00:00Z', '2099-01-01T02:00:00Z'):         # said once, however often it fails
            self.assertEqual(check(at), (None, 'blocked', 'Vendor has not answered; ' + UNDELIVERED))
        activate(True)
        event, state, blocker = check('2099-01-01T03:00:00Z')
        self.assertIsNotNone(event)
        self.assertEqual((state, blocker), ('blocked', 'Vendor has not answered'))

    def test_task_tick_runs_outcome_check_without_touching_requested_deadline(self):
        task = self.task(None, due='2098-12-31')
        item = self.add(task)
        with self.db.transaction() as uow:
            self.tasks.reconcile_snoozes(uow, now=FUTURE)
        self.assertEqual(self.rows("SELECT source_type,source_id FROM inbox_events WHERE event_type='outcome_verification_due'"),
                         [{'source_type': 'tasks', 'source_id': task['id']}])
        self.assertEqual(self.rows('SELECT due FROM tasks WHERE id=?', task['id'])[0]['due'], '2098-12-31')

    def archive_project(self, project_id):
        if not getattr(self, 'project_archive', None):
            self.release_todos = []
            self.project_archive = ProjectArchive(self.app, release_todos=lambda _, project, __: self.release_todos.append(project))
            self.project_archive.register(self.registry)
        # ProjectArchive has a Global descriptor, but no Task scope argument.
        return self.app.invoke(self.contexts[self.owner], 'project_archive',
                               {'project_id': project_id, 'rationale': 'The owner requested archival'},
                               {'idempotency_key': str(uuid4()),
                                'expected_revision': self.rows('SELECT revision FROM projects WHERE id=?', project_id)[0]['revision']})

    def test_project_archive_requires_settlement_before_hiding_required_work(self):
        task = self.task(self.alpha)
        outcome = self.add(task)
        result = self.archive_project(self.alpha)
        self.denied(result)
        self.assertEqual(result.to_dict()['error']['code'], 'unresolved_outcomes')
        self.assertEqual(self.release_todos, [])
        self.assertIsNone(self.rows('SELECT archived_at FROM projects WHERE id=?', self.alpha)[0]['archived_at'])
        self.assertEqual(self.outcome(task, outcome['id'])['state'], 'open')
        self.ok(self.decide(task, outcome, 'waive'))
        archived = self.archive_project(self.alpha)
        self.assertEqual(archived.status, 'ok', archived.to_dict())
        self.assertEqual(self.release_todos, [self.alpha])

    def test_nested_project_cascade_is_atomic_and_raw_sql_cannot_bypass(self):
        deepest, sibling = str(uuid4()), str(uuid4())
        with self.db.transaction() as uow:
            uow.repository('projects').update(self.beta, {'parent_id': self.alpha}, expected_revision=1)
            for identity, name, parent in ((deepest, 'Nested', self.beta), (sibling, 'Other branch', self.alpha)):
                uow.repository('projects').insert({'id': identity, 'slug': identity, 'name': name,
                                                     'workspace': identity, 'parent_id': parent})
        self.contexts = {actor: replace(ctx, allowed_project_ids=ctx.allowed_project_ids | {deepest, sibling})
                         for actor, ctx in self.contexts.items()}
        task = self.task(deepest)
        outcome = self.add(task)
        for project_id in (self.alpha, self.beta, deepest):
            result = self.archive_project(project_id)
            self.denied(result)
            self.assertEqual(result.to_dict()['error']['code'], 'unresolved_outcomes')
            with self.assertRaises(DomainError):
                with self.db.transaction() as uow:
                    uow.connection.execute('UPDATE projects SET archived_at=? WHERE id=?', (FUTURE, project_id))
        self.assertEqual(self.release_todos, [])
        self.assertEqual(self.rows('SELECT archived_at FROM projects'), [{'archived_at': None}] * 4)
        # Unrelated subtree can archive; the complete ancestor cascade can then
        # archive normally after this exact outcome has actually been confirmed.
        self.assertEqual(self.archive_project(sibling).status, 'ok')
        self.ok(self.decide(task, outcome, 'confirm'))
        result = self.archive_project(self.alpha)
        self.assertEqual(result.status, 'ok', result.to_dict())
        self.assertEqual(set(self.release_todos), {self.alpha, self.beta, deepest, sibling})
        self.assertEqual(self.rows('SELECT archived_with FROM projects WHERE id=?', deepest), [{'archived_with': self.alpha}])

    def test_legacy_tasks_without_outcomes_keep_existing_closure_semantics(self):
        task = self.task(None)
        self.ok(self.close(self.worker, task))
        self.ok(self.update(self.worker, task, {'status': 'open'}))
