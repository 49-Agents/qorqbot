"""Export and removal of Task plans (fields_json keys and agentic task-plan engine runs) during upgrade."""
import hashlib
import json
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace as NS
import unittest
from unittest import mock

from qorqut_agentic.layer import AgenticLayer
from qorqut_operations.application import Application, OperationRegistry
from qorqut_operations.contracts import DomainError, InvocationContext, PolicyDecision, Principal
from qorqut_operations.items import ItemContribution, ItemResolver
from qorqut_operations.storage.database import Database
from qorqut_operations.storage.sqlfunctions import install_sql_functions
from qorqut_operations.tasks.operations import TASK_ENTRIES, TaskOperations
from qorqut_operations.tasks.ports import TaskPorts

from qorqut.composition.assembly import host_assembly
from qorqut.instance_paths import InstancePaths
from qorqut.migration import task_plans_removal, upgrade
from qorqut.service.changes import ChangeFeed

STAMP = '2026-12-19T12:00:00Z'
OWNER = '00000000-0000-4000-8000-000000000001'
COORDINATOR = '00000000-0000-4000-8000-000000000002'
WORKER = '00000000-0000-4000-8000-000000000003'
RETIRED = '00000000-0000-4000-8000-000000000004'
PROJECT = '00000000-0000-4000-8000-000000000010'
HOST_ACTOR = {'actor_id': 'task-plans', 'actor_kind': 'host'}
SESSION_ACTOR = {'actor_id': 'workflow-runs', 'actor_kind': 'host'}


class _AllowAllPolicy:
    def resolve(self, ctx, descriptor, targets, uow):
        return PolicyDecision('allow', 'test', {})


def _profile(role, status='active'):
    return json.dumps({'role': {'id': role}, 'scope': {'kind': 'ecosystem'}, 'status': status})


def _seed_principals_and_project(conn, *, worker_role='session', include_retired=False):
    principals = [(OWNER, 'human', 'Owner'), (COORDINATOR, 'agent', 'Coordinator'), (WORKER, 'agent', 'Worker')]
    if include_retired:
        principals.append((RETIRED, 'agent', 'Retired'))
    for identity, kind, name in principals:
        conn.execute('INSERT INTO principals(id,kind,display_name,created_at,updated_at) VALUES(?,?,?,?,?)',
                     (identity, kind, name, STAMP, STAMP))
    conn.execute("INSERT INTO installation(id,installation_id,owner_principal_id,created_at,updated_at,management_coordinator_id) "
                 "VALUES('service','11111111-1111-4111-8111-111111111111',?,?,?,?)",
                 (OWNER, STAMP, STAMP, COORDINATOR))
    profiles = [(COORDINATOR, 'ordubashy', 'ordubashy', 'active'), (WORKER, 'worker', worker_role, 'active')]
    if include_retired:
        profiles.append((RETIRED, 'retired-agent', 'global-worker', 'retired'))
    for identity, name, role, status in profiles:
        conn.execute("INSERT INTO agent_profiles(agent_id,principal_id,name,workspace,status,profile_json,created_at,updated_at) "
                     "VALUES(?,?,?,?,?,?,?,?)",
                     (identity, identity, name, '/' + name, status, _profile(role, status=status), STAMP, STAMP))
    conn.execute("INSERT INTO projects(id,slug,workspace,name,created_at,updated_at) VALUES(?,'proj','/proj','Project One',?,?)",
                 (PROJECT, STAMP, STAMP))
    conn.execute("INSERT INTO project_configs(project_id,domain,config_json,created_at,updated_at) VALUES(?,'tasks','{}',?,?)",
                 (PROJECT, STAMP, STAMP))
    conn.execute("INSERT INTO project_configs(project_id,domain,config_json,created_at,updated_at) VALUES(NULL,'tasks','{}',?,?)",
                 (STAMP, STAMP))


class TaskPlansRemovalTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        root = Path(self.folder.name).resolve() / 'instance'
        (root / 'operations' / '.runtime').mkdir(parents=True)
        self.paths = InstancePaths(root, {})
        assembly = host_assembly(ChangeFeed())
        Database(self.paths.database, assembly=assembly).initialize_target().close()
        self.conn = sqlite3.connect(self.paths.database, isolation_level=None)
        self.addCleanup(self.conn.close)
        install_sql_functions(self.conn)
        self.conn.execute('PRAGMA foreign_keys=ON')
        _seed_principals_and_project(self.conn, include_retired=True)
        self.layer = AgenticLayer.initialize(self.paths.agentic_root, self.paths.agentic_runtime)

    def _insert_agentic_run(self, runtime_dir, *, run_id, workflow_ref, operation_id, with_details=False):
        actor = json.dumps(HOST_ACTOR if workflow_ref == 'task-plan' else SESSION_ACTOR)
        worker_actor = json.dumps({'actor_id': WORKER, 'actor_kind': 'agent'})
        with sqlite3.connect(runtime_dir / 'state.sqlite3') as conn:
            conn.execute('PRAGMA foreign_keys=ON')
            conn.execute(
                'INSERT INTO runs(run_id,workflow_ref,workflow_revision,created_at,updated_at,actor,control,selection,snapshot) '
                'VALUES(?,?,?,?,?,?,?,?,?)',
                (run_id, workflow_ref, 'rev-1', STAMP, STAMP, actor, 'active', '{}', json.dumps({'steps': []})),
            )
            conn.execute(
                "INSERT INTO workflow_ops(scope,operation_id,fingerprint,result,created_at) VALUES('start',?,?,?,?)",
                (operation_id, 'fp-start', json.dumps({'run': {'run_id': run_id, 'workflow_ref': workflow_ref}}), STAMP),
            )
            if not with_details:
                return
            conn.execute(
                'INSERT INTO run_arguments(run_id,name,value,source,note,confirmed,supplied_by,at,locked) '
                "VALUES(?,'topic','\"v\"','caller',NULL,1,?,?,0)",
                (run_id, OWNER, STAMP),
            )
            for step_id, state, verification in (('s1', 'completed', 'none'), ('s2', 'running', 'awaiting_review')):
                conn.execute(
                    'INSERT INTO run_steps(run_id,step_id,state,verification) VALUES(?,?,?,?)',
                    (run_id, step_id, state, verification),
                )
            conn.execute(
                'INSERT INTO invocations(invocation_id,tool_ref,purpose,actor,request_sha256,definition_revision,'
                'code_revision,status,failure_code,effect_state,started_at,ended_at,limits) VALUES(?,?,?,?,?,?,?,?,NULL,?,?,?,?)',
                ('inv-1', 'test/tool', 'step', worker_actor, '0' * 64, '1', '1', 'succeeded', 'committed', STAMP, STAMP, '{}'),
            )
            for step_id, op_id, status, inv_id in (('s1', 'done-1', 'completed', 'inv-1'), ('s2', 'sub-2', 'submitted', None)):
                conn.execute(
                    'INSERT INTO run_attempts(run_id,step_id,operation_id,at,updated_at,actor,note,output,status,invocation_id) '
                    'VALUES(?,?,?,?,?,?,?,?,?,?)',
                    (run_id, step_id, op_id, STAMP, STAMP, worker_actor, op_id, status, status, inv_id),
                )
                conn.execute(
                    'INSERT INTO workflow_ops(scope,operation_id,fingerprint,result,created_at) VALUES(?,?,?,?,?)',
                    (run_id, op_id, 'fp-' + op_id, json.dumps({'ok': True}), STAMP),
                )
            for ordinal, ev_type in enumerate(('run_started', 'step_completed', 'step_submitted'), 1):
                conn.execute(
                    'INSERT INTO run_events(run_id,ordinal,at,type,actor,payload) VALUES(?,?,?,?,?,?)',
                    (run_id, ordinal, STAMP, ev_type, worker_actor, '{}'),
                )

    def _insert_task_and_runs(self):
        t1_fields = {
            '$task': {
                'task_type': 'story',
                'overview': 'Keep overview',
                'status_line': 'In progress',
                'plan': ['First step', {'text': 'Second step', 'check': {'kind': 'review'}}],
                'plan_template': 'house-plans/publish-post',
                'queue_rank': 2.5,
            },
            'priority': 'high',
        }
        t2_fields = {
            '$task': {
                'task_type': 'task',
                'overview': '',
                'email_conversation_id': None,
                'plan': ['Archived plan step'],
            }
        }
        t3_fields = {'$task': {'status_line': 'Plain task'}}
        self.conn.execute(
            "INSERT INTO tasks(project_id,id,title,status,worker_ids_json,fields_json,archived,created_by,created_at,updated_at) "
            "VALUES(?,'t1','Planned task','working',?,?,0,?,?,?)",
            (PROJECT, json.dumps([WORKER]), json.dumps(t1_fields), OWNER, STAMP, STAMP),
        )
        self.conn.execute(
            "INSERT INTO relationships(id,project_id,from_type,from_id,to_type,to_id,role,created_at,updated_at) "
            "VALUES('rel1',?,'task','t1','agent',?,'assigned_to',?,?)",
            (PROJECT, WORKER, STAMP, STAMP),
        )
        self.conn.execute(
            "INSERT INTO tasks(project_id,id,title,status,worker_ids_json,fields_json,archived,created_by,created_at,updated_at) "
            "VALUES(NULL,'t2','Old global task','done',?,?,1,?,?,?)",
            (json.dumps([RETIRED]), json.dumps(t2_fields), OWNER, STAMP, STAMP),
        )
        self.conn.execute(
            "INSERT INTO relationships(id,project_id,from_type,from_id,to_type,to_id,role,created_at,updated_at) "
            "VALUES('rel2',NULL,'task','t2','agent',?,'assigned_to',?,?)",
            (RETIRED, STAMP, STAMP),
        )
        self.conn.execute(
            "INSERT INTO tasks(project_id,id,title,status,worker_ids_json,fields_json,archived,created_by,created_at,updated_at) "
            "VALUES(?,'t3','No plan task','open','[]',?,0,?,?,?)",
            (PROJECT, json.dumps(t3_fields), OWNER, STAMP, STAMP),
        )
        # Raw Task-plan engine run with step actions, arguments, invocations and workflow_ops.
        plan_run_id = 'run-plan-1'
        self._insert_agentic_run(self.paths.agentic_runtime, run_id=plan_run_id, workflow_ref='task-plan',
                                 operation_id='plan-t1-op', with_details=True)
        # Session workflow run (must be preserved).
        session_run_id = 'run-session-1'
        self._insert_agentic_run(self.paths.agentic_runtime, run_id=session_run_id,
                                 workflow_ref='house-plans/publish-post', operation_id='session-run-op')
        self.conn.execute(
            "INSERT INTO workflow_runs(id,workflow_ref,description,agent_id,session,state,requested_by,requested_kind,"
            "engine_run_id,queued_at) VALUES('wr1','house-plans/publish-post','Publish',?,'fresh','running',?,'owner',?,?)",
            (WORKER, OWNER, session_run_id, STAMP),
        )
        # Pending plan_step_submitted inbox delivery vs normal task delivery.
        self.conn.execute(
            "INSERT INTO inbox_events(id,project_id,source_type,source_id,event_type,summary,created_at) "
            "VALUES(1,?,'tasks','t1','plan_step_submitted','Step s2 waits for confirmation',?)",
            (PROJECT, STAMP),
        )
        self.conn.execute(
            "INSERT INTO inbox_events(id,project_id,source_type,source_id,event_type,summary,created_at) "
            "VALUES(2,?,'tasks','t3','created','New task',?)",
            (PROJECT, STAMP),
        )
        self.conn.execute('INSERT INTO inbox_deliveries(agent_id,event_id) VALUES(?,1)', (COORDINATOR,))
        self.conn.execute('INSERT INTO inbox_deliveries(agent_id,event_id) VALUES(?,2)', (WORKER,))
        return plan_run_id, session_run_id

    def _read_agentic(self, sql, params=()):
        with sqlite3.connect(self.paths.agentic_runtime / 'state.sqlite3') as conn:
            return conn.execute(sql, params).fetchall()

    def test_exports_strips_and_removes_task_plans_preserving_holders_and_session_workflows(self):
        plan_run_id, session_run_id = self._insert_task_and_runs()

        result = upgrade.apply(self.conn, paths=self.paths)
        summary = result['task_plans']
        self.assertTrue(summary['archived'])
        self.assertEqual((summary['tasks'], summary['runs'], summary['settled_deliveries']), (2, 1, 1))
        archive = Path(summary['archive'])
        self.assertEqual(archive.parent, self.paths.instance_root / 'archive')
        self.assertTrue(archive.name.startswith('task-plans-'))
        self.assertFalse(Path(str(archive) + '.partial').exists())

        # Exported files and checksums.
        for name in ('task_plans.json', 'task_plan_runs.json', 'README.md', 'SHA256SUMS'):
            self.assertTrue((archive / name).is_file(), name)
        sums = dict(line.split('  ', 1)[::-1] for line in (archive / 'SHA256SUMS').read_text(encoding='utf-8').splitlines())
        self.assertEqual(set(sums), {'task_plans.json', 'task_plan_runs.json', 'README.md'})
        for name, expected_hash in sums.items():
            self.assertEqual(hashlib.sha256((archive / name).read_bytes()).hexdigest(), expected_hash)

        exported_tasks = json.loads((archive / 'task_plans.json').read_text(encoding='utf-8'))
        self.assertEqual(len(exported_tasks), 2)
        by_id = {item['task_id']: item for item in exported_tasks}
        self.assertEqual(by_id['t1']['project_id'], PROJECT)
        self.assertEqual(by_id['t1']['title'], 'Planned task')
        self.assertEqual(by_id['t1']['status'], 'working')
        self.assertEqual(set(by_id['t1']['values']), {'plan', 'plan_template', 'queue_rank'})
        self.assertEqual(by_id['t1']['values']['plan_template'], 'house-plans/publish-post')
        self.assertEqual(by_id['t1']['values']['queue_rank'], 2.5)
        self.assertEqual(by_id['t2']['project_id'], None)
        self.assertEqual(by_id['t2']['values'], {'plan': ['Archived plan step']})

        exported_runs = json.loads((archive / 'task_plan_runs.json').read_text(encoding='utf-8'))
        self.assertEqual(len(exported_runs), 1)
        self.assertEqual(exported_runs[0]['run']['run_id'], plan_run_id)
        self.assertEqual(exported_runs[0]['run']['workflow_ref'], 'task-plan')
        self.assertEqual(len(exported_runs[0]['steps']), 2)
        self.assertEqual(len(exported_runs[0]['attempts']), 2)
        self.assertGreaterEqual(len(exported_runs[0]['events']), 3)
        self.assertGreaterEqual(len(exported_runs[0]['workflow_ops']), 3)

        # Operations DB stripped, holders and other fields preserved.
        t1_row = self.conn.execute("SELECT worker_ids_json, fields_json, revision FROM tasks WHERE id='t1'").fetchone()
        self.assertEqual(json.loads(t1_row[0]), [WORKER])
        self.assertEqual(json.loads(t1_row[1]), {
            '$task': {'task_type': 'story', 'overview': 'Keep overview', 'status_line': 'In progress'},
            'priority': 'high',
        })
        self.assertEqual(t1_row[2], 2)
        t2_row = self.conn.execute("SELECT worker_ids_json, fields_json, revision FROM tasks WHERE id='t2'").fetchone()
        self.assertEqual(json.loads(t2_row[0]), [RETIRED])
        self.assertEqual(json.loads(t2_row[1]), {})
        self.assertEqual(t2_row[2], 2)
        t3_row = self.conn.execute("SELECT fields_json, revision FROM tasks WHERE id='t3'").fetchone()
        self.assertEqual(json.loads(t3_row[0]), {'$task': {'status_line': 'Plain task'}})
        self.assertEqual(t3_row[1], 1)
        self.assertEqual(self.conn.execute("SELECT to_id FROM relationships WHERE id='rel1'").fetchone()[0], WORKER)
        self.assertEqual(self.conn.execute("SELECT to_id FROM relationships WHERE id='rel2'").fetchone()[0], RETIRED)

        # Settled deliveries.
        self.assertEqual(self.conn.execute('SELECT outcome FROM inbox_deliveries WHERE event_id=1').fetchone()[0],
                         'task plans removed')
        self.assertIsNone(self.conn.execute('SELECT acknowledged_at FROM inbox_deliveries WHERE event_id=2').fetchone()[0])

        # Agentic store: task-plan run gone, session workflow run and saved workflows untouched.
        self.assertEqual(self._read_agentic('SELECT run_id FROM runs'), [(session_run_id,)])
        for table in ('run_steps', 'run_attempts', 'run_events', 'run_arguments'):
            self.assertEqual(self._read_agentic(f'SELECT count(*) FROM {table} WHERE run_id=?', (plan_run_id,))[0][0], 0)
        self.assertEqual(self._read_agentic('SELECT count(*) FROM workflow_ops WHERE scope=?', (plan_run_id,))[0][0], 0)
        self.assertEqual(self._read_agentic("SELECT count(*) FROM workflow_ops WHERE scope='start' AND operation_id='plan-t1-op'")[0][0], 0)
        self.assertEqual(self._read_agentic('SELECT count(*) FROM runs WHERE run_id=?', (session_run_id,))[0][0], 1)
        self.assertEqual(self.conn.execute("SELECT state FROM workflow_runs WHERE id='wr1'").fetchone()[0], 'running')

        # Stripped Task is still readable (tasks_get) and closable (tasks_complete).
        db = Database(self.paths.database, assembly=host_assembly(ChangeFeed())).open_existing()
        self.addCleanup(db.close)
        registry = OperationRegistry(TASK_ENTRIES)
        app = Application(db, registry, policy=_AllowAllPolicy())
        noop = lambda *a, **k: None
        items = ItemResolver(app, [ItemContribution('test', ('task',), NS(resource=noop, resolve=noop, relationship_item=noop,
                                                                          fingerprint=noop))],
                             candidates=NS(candidates=lambda *a: ()))
        ops = TaskOperations(app, items, ports=TaskPorts(
            assignees=NS(protect=noop, owner_directed=lambda *a: False, worker_excluded=lambda *a: False),
            references=NS(types=('task',), host_types=(), resolve=noop, derived=noop),
            routing=NS(routes=lambda *a: ((), ()), snooze_routes=lambda *a: ()),
            boards=NS(workers_named=noop)))
        for descriptor in ops.descriptors():
            registry.register(descriptor)
        ctx = InvocationContext(Principal(OWNER, 'human'), project_id=PROJECT, allowed_project_ids=frozenset({PROJECT}),
                              request_id='req-1')
        got = app.invoke(replace_ctx(ctx, 'req-1'), 'tasks_get', {'task_id': 't1'})
        self.assertEqual(got.status, 'ok', got.error)
        self.assertEqual(got.data['task']['id'], 't1')
        for retired in ('plan', 'plan_template', 'queue_rank', 'plan_steps'):
            self.assertNotIn(retired, got.data['task'])
        closed = app.invoke(replace_ctx(ctx, 'req-2'), 'tasks_complete', {'task_id': 't1'},
                            {'idempotency_key': 'complete-t1', 'expected_revision': got.data['task']['revision']})
        self.assertEqual(closed.status, 'ok', closed.error)
        self.assertEqual(closed.data['task']['status'], 'done')

        # Second run is a no-op and writes no second archive.
        again = upgrade.apply(self.conn, paths=self.paths)
        self.assertEqual(again['task_plans'], {
            'archived': False, 'archive': None, 'tasks': 0, 'runs': 0, 'orphaned_start_ops': 0, 'settled_deliveries': 0,
        })
        self.assertEqual(len(list((self.paths.instance_root / 'archive').iterdir())), 1)

    def test_nothing_to_do_logs_and_skips_even_without_paths(self):
        with self.assertLogs('qorqut.migration.task_plans_removal', level='INFO') as logs:
            result = upgrade.apply(self.conn)
        self.assertEqual(result['task_plans'], {
            'archived': False, 'archive': None, 'tasks': 0, 'runs': 0, 'orphaned_start_ops': 0, 'settled_deliveries': 0,
        })
        self.assertTrue(any('nothing to archive' in message for message in logs.output))
        self.assertFalse((self.paths.instance_root / 'archive').exists())

    def test_refuses_without_paths_or_unwritable_archive_before_any_change(self):
        plan_run_id, _ = self._insert_task_and_runs()
        with self.assertRaisesRegex(DomainError, 'Run the offline upgrade command'):
            upgrade.apply(self.conn)
        self.assertIn('plan_template', self.conn.execute("SELECT fields_json FROM tasks WHERE id='t1'").fetchone()[0])
        self.assertEqual(self._read_agentic('SELECT count(*) FROM runs WHERE run_id=?', (plan_run_id,))[0][0], 1)

        (self.paths.instance_root / 'archive').write_text('not a directory', encoding='utf-8')
        with self.assertRaisesRegex(DomainError, 'could not be written'):
            upgrade.apply(self.conn, paths=self.paths)
        self.assertIn('plan_template', self.conn.execute("SELECT fields_json FROM tasks WHERE id='t1'").fetchone()[0])
        self.assertEqual(self.conn.execute("SELECT revision FROM tasks WHERE id='t1'").fetchone()[0], 1)
        self.assertIsNone(self.conn.execute('SELECT acknowledged_at FROM inbox_deliveries WHERE event_id=1').fetchone()[0])
        self.assertEqual(self._read_agentic('SELECT count(*) FROM runs WHERE run_id=?', (plan_run_id,))[0][0], 1)

    def test_transaction_rollback_discards_archive_and_preserves_both_stores(self):
        plan_run_id, _ = self._insert_task_and_runs()
        with mock.patch.object(upgrade, '_report', side_effect=DomainError('simulated_failure', 'stop before commit')):
            with self.assertRaises(DomainError):
                upgrade.apply(self.conn, paths=self.paths)
        self.assertFalse(self.conn.in_transaction)
        self.assertIn('plan_template', self.conn.execute("SELECT fields_json FROM tasks WHERE id='t1'").fetchone()[0])
        self.assertEqual(self._read_agentic('SELECT count(*) FROM runs WHERE run_id=?', (plan_run_id,))[0][0], 1)
        archive_dir = self.paths.instance_root / 'archive'
        self.assertEqual(list(archive_dir.iterdir()) if archive_dir.exists() else [], [])

    def test_upgrade_from_earlier_state_runs_retire_and_task_plans_removal(self):
        old_root = Path(self.folder.name).resolve() / 'legacy-instance'
        (old_root / 'operations' / '.runtime').mkdir(parents=True)
        old_paths = InstancePaths(old_root, {})
        before = upgrade.chain(tables=())[upgrade.STATES.index('session_schedules')][0]
        Database(old_paths.database, assembly=before).initialize_target().close()
        conn = sqlite3.connect(old_paths.database, isolation_level=None)
        self.addCleanup(conn.close)
        install_sql_functions(conn)
        _seed_principals_and_project(conn, worker_role='global-worker')
        (old_paths.agent_workspace(WORKER) / 'files').mkdir(parents=True)
        (old_paths.agent_workspace(WORKER) / 'files' / 'note.txt').write_text('keep')
        conn.execute(
            "INSERT INTO tasks(project_id,id,title,status,worker_ids_json,fields_json,archived,created_by,created_at,updated_at) "
            "VALUES(?,'t-old','Delegated task','open',?,?,0,?,?,?)",
            (PROJECT, json.dumps([WORKER]), json.dumps({'$task': {'plan': ['Step A'], 'plan_template': 'house-plans/publish-post', 'queue_rank': 1}}),
             OWNER, STAMP, STAMP),
        )
        AgenticLayer.initialize(old_paths.agentic_root, old_paths.agentic_runtime)
        plan_run_id = 'run-plan-old'
        self._insert_agentic_run(old_paths.agentic_runtime, run_id=plan_run_id, workflow_ref='task-plan',
                                 operation_id='plan-old', with_details=True)

        result = upgrade.apply(conn, paths=old_paths)
        self.assertTrue(result['retired']['archived'])
        self.assertTrue(result['task_plans']['archived'])
        self.assertEqual((result['task_plans']['tasks'], result['task_plans']['runs']), (1, 1))
        # Worker retirement handed the Task to the coordinator, and task-plan removal stripped the plan keys.
        row = conn.execute("SELECT worker_ids_json, fields_json FROM tasks WHERE id='t-old'").fetchone()
        self.assertEqual(json.loads(row[0]), [COORDINATOR])
        self.assertEqual(json.loads(row[1]), {})
        with sqlite3.connect(old_paths.agentic_runtime / 'state.sqlite3') as aconn:
            self.assertEqual(aconn.execute('SELECT count(*) FROM runs WHERE run_id=?', (plan_run_id,)).fetchone()[0], 0)


def replace_ctx(ctx, request_id):
    return InvocationContext(ctx.principal, project_id=ctx.project_id, allowed_project_ids=ctx.allowed_project_ids,
                             request_id=request_id)


if __name__ == '__main__':
    unittest.main()
