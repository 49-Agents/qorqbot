"""Task outcome owner clicks traverse the real ASGI transport and acceptance ledger."""
import json
from dataclasses import replace
from types import SimpleNamespace as NS
from uuid import uuid4

from qorqut.transport.http import HTTPAPI
from test_task_closure_actions import Harness

from starlette.applications import Starlette
from starlette.routing import Route
from starlette.testclient import TestClient


class OutcomeDashboardTest(Harness):
    def setUp(self):
        super().setUp()
        self.authenticated = self.owner
        api = HTTPAPI.__new__(HTTPAPI)
        api.runtime = NS(database=self.db, registry=self.registry, application=self.app, require_authority=lambda: None)
        api.authentication = NS(installation_owner=lambda: (self.contexts[self.authenticated].principal,))
        api.origins = NS(validate=lambda request, **kwargs: None)
        api.statuses, api.owner_routes = {}, {}
        api.route_counters = NS(record=lambda *args, **kwargs: None)
        def context(actor, slug=None):
            project = {None: None, 'alpha': self.alpha, 'beta': self.beta}[slug]
            return replace(self.contexts[actor.principal.id], project_id=project, review_project_id=project), None
        api.context = context
        async def handler(request):
            return await api(request)
        self.client = TestClient(Starlette(routes=[Route('/api/{path:path}', handler, methods=['POST'])]))
        self.addCleanup(self.client.close)

    def enroll(self, project, key):
        task = self.task(project, title='Finish ' + key)
        added = self.ok(self.invoke(self.lead, 'tasks_outcome_add', dict(task_id=task['id'], outcome_key=key,
            description='Verify ' + key, source_ref='submission:1#clause:' + key, evidence_key='exact:' + key,
            evidence_requirement='Inspect the matching artifact', next_actor_id=self.worker,
            next_check_at='2099-01-01T00:00:00Z'), project))
        return task, added['outcomes'][0]

    def request(self, path, task, item, *, decision='confirm', headers=None, **extra):
        args = dict(task_id=task['id'], outcome_id=item['id'], expected_outcome_revision=item['revision'],
                    decision=decision, reason='Owner inspected the exact result', idempotency_key=str(uuid4()))
        args.update(extra)
        return self.client.post(f'/api/{path}/operations/tasks_outcome_decide', json=args, headers=headers or {})

    def test_authentic_owner_confirms_exact_outcome_in_project_and_global(self):
        for project, url, decision in ((self.alpha, 'project/alpha', 'confirm'), (None, 'root', 'waive')):
            task, item = self.enroll(project, decision)
            key = str(uuid4())
            first = self.request(url, task, item, decision=decision, idempotency_key=key)
            retry = self.request(url, task, item, decision=decision, idempotency_key=key)
            self.assertEqual(first.status_code, 200, first.text)
            self.assertEqual(first.json()['data']['task'], retry.json()['data']['task'])
            saved = first.json()['data']['task']['outcomes'][0]
            self.assertEqual(saved['evidence_label'], {'confirm': 'owner_confirmed', 'waive': 'owner_waived'}[decision])
            self.assertEqual(saved['evidence_recorded_by'], self.owner)
            self.assertEqual(first.json()['data']['task']['status'], 'open')  # no automatic Task closure
            self.assertEqual(self.rows('SELECT count(*) n FROM task_outcome_evidence WHERE outcome_id=?', item['id']), [{'n': 1}])

    def decision_events(self, task):
        return self.rows("SELECT * FROM inbox_events WHERE source_type='tasks' AND source_id=? AND project_id IS ? "
                         "AND event_type LIKE '%outcome_decided%' ORDER BY id", task['id'], task['project_id'])

    def test_outcome_only_cue_is_exact_and_not_repeated_on_retry(self):
        for project, url, decision in ((self.alpha, 'project/alpha', 'confirm'), (None, 'root', 'waive')):
            task, item = self.enroll(project, decision)
            key = str(uuid4())
            first = self.request(url, task, item, decision=decision, idempotency_key=key)
            self.assertEqual(first.status_code, 200, first.text)
            self.assertEqual(self.request(url, task, item, decision=decision, idempotency_key=key).status_code, 200)
            updated = first.json()['data']['task']
            self.assertEqual(updated['revision'], task['revision'])
            decided, = self.decision_events(task)
            saved, = updated['outcomes']
            self.assertEqual(json.loads(decided['visibility_json'])['outcome_decision'],
                             {'outcome_id': item['id'], 'revision': saved['revision'],
                              'decision': decision, 'evidence_id': saved['evidence_id']})
            self.assertEqual(decided['actor_id'], self.owner)
            self.assertNotIn('inspected', decided['summary'])
            self.assertEqual({r['agent_id'] for r in self.rows("SELECT agent_id FROM inbox_deliveries WHERE event_id=?",
                             decided['id'])}, {self.lead, self.worker})
            self.assertEqual(self.request(url, task, item, decision=decision).status_code, 409)
            self.assertEqual(len(self.decision_events(task)), 1)

    def test_reopen_of_closed_task_coalesces_with_its_task_change(self):
        task, item = self.enroll(self.alpha, 'reopen')
        first = self.request('project/alpha', task, item)
        self.assertEqual(first.status_code, 200)
        closed = self.ok(self.close(self.owner, task))
        high = self.rows('SELECT max(id) AS found FROM inbox_events')[0]['found']
        response = self.request('project/alpha', closed, first.json()['data']['task']['outcomes'][0], decision='reopen',
                                next_actor_id=self.worker, next_check_at='2099-01-01T00:00:00Z')
        self.assertEqual(response.status_code, 200, response.text)
        after, = self.rows("SELECT * FROM inbox_events WHERE source_type='tasks' AND source_id=? AND id>?",
                           task['id'], high)
        self.assertEqual(set(after['event_type'].split(',')), {'updated', 'outcome_decided'})
        self.assertEqual(json.loads(after['visibility_json'])['outcome_decision']['decision'], 'reopen')

    def test_unaddressable_decision_persists_without_substitute_delivery(self):
        task, item = self.enroll(None, 'no_delivery')
        with self.db.transaction() as uow:
            uow.connection.execute("UPDATE principals SET active=0 WHERE id IN (?,?)", (self.lead, self.worker))
        response = self.request('root', task, item)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['data']['task']['outcomes'][0]['evidence_label'], 'owner_confirmed')
        self.assertEqual(self.decision_events(task), [])

    def test_token_mismatch_stale_revision_and_scope_do_not_make_evidence(self):
        project_task, item = self.enroll(self.alpha, 'project')
        global_task, global_item = self.enroll(None, 'global')
        for url, task, outcome in (('project/alpha', project_task, item), ('root', global_task, global_item)):
            denied = self.request(url, task, outcome, headers={'Authorization': 'Bearer not-an-owner-session'})
            self.assertEqual(denied.status_code, 403, denied.text)
            self.authenticated = self.worker
            denied = self.request(url, task, outcome)
            self.assertEqual(denied.status_code, 403, denied.text)
            self.authenticated = self.owner
            stale = self.request(url, task, outcome, expected_outcome_revision=outcome['revision'] + 1)
            self.assertEqual(stale.status_code, 409, stale.text)
        tampered = self.request('project/alpha', global_task, global_item, scope='global')
        self.assertEqual(tampered.status_code, 403, tampered.text)
        for response in (self.request('root', project_task, item),
                         self.request('project/beta', project_task, item),
                         self.request('project/alpha', project_task, global_item)):
            self.assertGreaterEqual(response.status_code, 400, response.text)
        self.assertEqual(self.rows('SELECT * FROM task_outcome_evidence'), [])
