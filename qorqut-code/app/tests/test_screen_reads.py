"""The reads that answer a whole screen of the owner's dashboard at once, on the service as it is assembled: each part is what
the single read of today answers, a part that fails leaves the others, and a 304 never hides a change."""
from datetime import datetime, timedelta, timezone
import json
import sqlite3
import sys
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest import mock
import zlib

import anyio

sys.path.insert(0, str(Path(__file__).parent))

import no_real_clients  # noqa: E402,F401 - before every product import
from starlette.testclient import TestClient  # noqa: E402
from test_extension_runtime import EXAMPLE, RuntimeCase  # noqa: E402

from qorqut_operations.contracts import DomainError, InvocationOptions, new_id  # noqa: E402

from qorqut import owner_work  # noqa: E402
from qorqut.transport import http, start  # noqa: E402

ORIGIN, STAMP = 'http://127.0.0.1:18765', '2026-12-01T00:00:00.000000Z'


def setUpModule():
    """One service for all the tests of this file; each makes what it needs under names of its own."""
    global SERVICE
    SERVICE = Service()
    try:
        SERVICE.start()
    except BaseException:
        SERVICE.close()
        raise


def tearDownModule():
    SERVICE.close()


class Service(RuntimeCase):
    FOLDER = EXAMPLE

    def __init__(self):
        super().__init__('start')

    def start(self):
        from qorqut.service.main import assemble
        type(self).setUpClass()
        self.setUp()
        self.app = assemble(self.export, paths=self.paths, origins=[ORIGIN], endpoint=ORIGIN, make_tables=True)
        self.runtime = self.app.state.runtime
        self.runtime.own_instance()
        self.addCleanup(self.runtime.release_instance)
        self.client = TestClient(self.app, base_url=ORIGIN)

    def close(self):
        self.doCleanups()
        type(self).doClassCleanups()


class ScreenCase(unittest.TestCase):
    def setUp(self):
        self.app, self.runtime, self.client = SERVICE.app, SERVICE.runtime, SERVICE.client

    def get(self, path, **headers):
        return self.client.get('/api' + path, headers=headers)

    def call(self, operation, arguments, project=None, revision=None):
        """An operation as the dashboard calls it; the data of its answer."""
        body = {**arguments, 'idempotency_key': new_id(), **({'expected_revision': revision} if revision else {})}
        answer = self.client.post(f'/api/{f"project/{project}" if project else "root"}/operations/{operation}', json=body,
                                  headers={'origin': ORIGIN})
        self.assertIn(answer.status_code, (200, 201), answer.text)
        return answer.json()['data']

    def sql(self, statement, *values):
        with self.runtime.database.transaction() as uow:
            uow.connection.execute(statement, values)

    def project(self):
        slug = 'p' + new_id()[:8]
        self.sql('INSERT INTO projects(id,slug,workspace,name,created_at,updated_at) VALUES(?,?,?,?,?,?)',
                 new_id(), slug, '/w/' + slug, slug.title(), *[STAMP] * 2)
        return slug

    def task(self, title, project=None):
        return self.call('tasks_create', {'title': title}, project)['task']

    def routine(self, planned=True):
        """A Global one, whose next slot the engine has ``planned`` or not yet; its operation has no route of its own on the dashboard."""
        context, _ = self.app.state.http_api.context(SimpleNamespace(principal=SimpleNamespace(id=SERVICE.created['owner_principal_id'])))
        result = self.runtime.application.invoke(context, 'schedules_script_set', {
            'scope': 'global', 'name': 'Routine ' + new_id()[:8], 'program': 'maintenance.nightly', 'arguments': {}, 'target': 'root',
            'when': {'kind': 'cron', 'cron': '0 3 * * *', 'timezone': 'UTC'}}, InvocationOptions(idempotency_key=new_id()))
        self.assertEqual(result.status, 'ok', result.error)
        if planned:
            self.sql("UPDATE schedules SET next_at='2099-01-01T03:00:00.000000Z' WHERE next_at IS NULL")

    def worker(self, task):
        """Puts an agent to work on the Task; its id."""
        with self.runtime.database.read() as uow:
            agent = uow.connection.execute("SELECT id FROM principals WHERE kind='agent' LIMIT 1").fetchone()[0]
        self.sql('UPDATE tasks SET worker_ids_json=? WHERE id=?', json.dumps([agent]), task['id'])
        return agent

    def waiting(self, task, project=None):
        """Makes the Task wait for a question to the owner."""
        signoff = self.call('signoffs_input_create', {'request_key': new_id(), 'form': {
            'title': 'Which one?', 'explanation': 'One of them', 'kind': 'question', 'selection_mode': 'none'}}, project)['signoff']
        self.sql("INSERT INTO signoff_source_links(id,signoff_id,source_type,source_id,source_project_id,source_namespace,created_by,"
                 "created_at) SELECT ?,?,'task',id,project_id,coalesce('project:' || project_id,'global'),created_by,created_at "
                 "FROM tasks WHERE id=?", new_id(), signoff['id'], task['id'])


class WorkTests(ScreenCase):
    def work(self, query='', tag=None):
        answer = self.get('/root/work' + query, **({'if-none-match': tag} if tag else {}))
        self.assertIn(answer.status_code, (200, 304), answer.text)
        self.assertEqual(answer.headers['cache-control'], 'private, no-store')
        return answer

    def singly(self, slug):
        base, rows, cursor = f'/project/{slug}' if slug else '/root', [], None
        while True:
            page = self.client.post(f'/api{base}/operations/tasks_list', headers={'origin': ORIGIN}, json={
                'parent_id': None, 'snooze_filter': 'all', 'include_closed': False, 'limit': 100, **({'cursor': cursor} if cursor else {})})
            self.assertEqual(page.status_code, 200, page.text)
            rows += page.json()['data']['tasks']
            cursor = page.json()['data']['next_cursor']
            if not cursor:
                return rows, self.get(base + '/routines').json()['routines']

    def test_every_scope_has_the_rows_of_its_single_reads(self):
        slug, gone = self.project(), self.project()
        self.sql('UPDATE projects SET archived_at=? WHERE slug=?', STAMP, gone)
        first, second = self.task('One', slug), self.task('Two', slug)
        self.call('tasks_create', {'title': 'Beneath', 'parent_id': first['id']}, slug)
        self.call('tasks_update', {'task_id': second['id'], 'changes': {'blocked_by': [first['id']]}}, slug, second['revision'])
        for number in range(103):
            self.sql("INSERT INTO tasks(id,title,status,created_by,created_at,updated_at) SELECT ?,?,'open',owner_principal_id,?,? "
                     "FROM installation", new_id(), f'Many {number}', *[STAMP] * 2)
        self.routine(planned=False)
        scopes = self.work().json()['scopes']
        listed = [project['slug'] for project in self.get('/project').json()]
        self.assertEqual([scope['project'] for scope in scopes], [None, *listed])
        self.assertIn(slug, listed)
        self.assertNotIn(gone, listed)
        for scope in scopes:
            tasks, routines = self.singly(scope['project'])
            self.assertEqual(scope['tasks'], {'status': 'ok', 'rows': tasks})
            self.assertEqual(scope['routines'], {'status': 'ok', 'rows': routines})
        self.assertGreater(len(scopes[0]['tasks']['rows']), 100)
        self.assertTrue(scopes[0]['routines']['rows'])
        self.assertEqual(self.work('?project=' + slug).json(), {'scopes': [scopes[1 + listed.index(slug)]]})
        self.assertEqual(self.work('?project=').json(), {'scopes': scopes[:1]})
        self.assertEqual(self.get('/root/work?project=' + gone).status_code, 404)
        self.assertEqual(self.get('/root/work', authorization='Bearer x').status_code, 403)

    def test_a_scope_that_fails_is_an_error_in_its_own_place(self):
        slug = self.project()
        self.task('Still listed', slug)
        opened = self.runtime.application.open_read

        def refusing(context, operation, arguments, uow):
            if operation == 'tasks_list' and context.project_id is None:
                raise DomainError('policy_denied', 'Not here')
            return opened(context, operation, arguments, uow)
        with mock.patch.object(self.runtime.application, 'open_read', refusing):
            failing = self.work()
        scopes = {scope['project']: scope for scope in failing.json()['scopes']}
        self.assertEqual(scopes[None]['tasks']['status'], 'error')
        self.assertEqual(scopes[None]['tasks']['error']['code'], 'policy_denied')
        self.assertEqual(scopes[None]['routines']['status'], 'ok')
        self.assertEqual([row['title'] for row in scopes[slug]['tasks']['rows']], ['Still listed'])
        # What failed may work again without a write, so no tag may stand for it.
        self.assertNotIn('etag', failing.headers)

    def test_it_reads_only_the_tables_its_tag_counts(self):
        slug = self.project()
        task = self.task('Waits', slug)
        self.waiting(task, slug)
        self.worker(task)
        self.routine()
        seen, database = set(), self.runtime.database

        def authorizer(action, table, column, name, source):
            if action == sqlite3.SQLITE_READ and table:
                seen.add(table)
            return sqlite3.SQLITE_OK
        connect = database._connect

        def watched():
            connection = connect()
            connection.set_authorizer(authorizer)
            return connection
        with mock.patch.object(database, '_connect', watched):
            for connection in list(database._pool):
                connection.set_authorizer(authorizer)
            try:
                owner_work.work(self.runtime, self.app.state.http_api.compatibility, SERVICE.created['owner_principal_id'])
            finally:
                for connection in list(database._pool):
                    connection.set_authorizer(None)
        with database.read() as uow:
            stored = {row[0] for row in uow.connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertEqual((seen & stored) ^ owner_work.TABLES, {'change_sequences'})

    def test_a_tag_answers_304_until_anything_shown_changes(self):
        slug = self.project()
        task = self.task('Changes', slug)
        self.routine()
        agent = self.worker(task)
        soon = (datetime.now(timezone.utc) + timedelta(hours=1)).strftime('%Y-%m-%dT%H:%M:%S.%fZ')
        changes = {
            'a Task': lambda: self.call('tasks_update', {'task_id': task['id'], 'changes': {'title': 'Changed'}}, slug, task['revision']),
            'a Signoff': lambda: self.waiting(task, slug),
            'a Routine': self.routine,
            'an agent': lambda: self.sql('UPDATE principals SET display_name=? WHERE id=?', 'Renamed', agent),
            'a project': lambda: self.sql('UPDATE projects SET name=? WHERE slug=?', 'Renamed', slug),
            'a new project': self.project,
            'a Task put to sleep': lambda: self.sql('UPDATE tasks SET snoozed_until=? WHERE id=?', soon, task['id'])}
        for name, change in changes.items():
            with self.subTest(name):
                before = self.work()
                self.assertEqual(self.work(tag=before.headers['etag']).status_code, 304)
                change()
                after = self.work(tag=before.headers['etag'])
                self.assertEqual(after.status_code, 200)
                self.assertNotEqual(after.json(), before.json())
        # No write wakes a Task or lets it stand still: the clock does.
        asleep = self.work()
        with mock.patch.object(owner_work, 'timestamp', lambda: soon[:11] + '23:59:59.999999Z'):
            self.assertEqual(self.work(tag=asleep.headers['etag']).status_code, 200)


class EventScopeTests(ScreenCase):
    def test_a_change_event_names_the_scopes_of_each_kind(self):
        slug = self.project()
        project = next(row['id'] for row in self.get('/project').json() if row['slug'] == slug)
        events = self.runtime.changes.subscribe()
        self.addCleanup(self.runtime.changes.unsubscribe, events)

        def scopes(operation):
            while True:
                event = events.queue.get(timeout=5)
                if event['operation'] == operation:
                    return event.get('scopes')
        task = self.task('In a project', slug)
        self.assertEqual(scopes('tasks_create')['tasks'], [project])
        self.call('tasks_update', {'task_id': task['id'], 'changes': {'title': 'Changed'}}, slug, task['revision'])
        self.assertEqual(scopes('tasks_update')['tasks'], [project])
        self.task('Global')
        self.assertEqual(scopes('tasks_create')['tasks'], ['global'])
        self.runtime.changes.publish_wildcard()
        self.assertIsNone(scopes('external_write'))


class TaskViewTests(ScreenCase):
    def view(self, task_id, slug='', tag=None):
        answer = self.get(f'/root/task-view?task_id={task_id}&project={slug or ""}', **({'if-none-match': tag} if tag else {}))
        self.assertIn(answer.status_code, (200, 304), answer.text)
        self.assertEqual(answer.headers['cache-control'], 'private, no-store')
        return answer

    def singly(self, task_id, slug=None):
        """The five reads as the page sends them (js/record-workspace.js, js/tasks.js)."""
        base, item = f'/project/{slug}' if slug else '/root', {'type': 'task', 'id': task_id}
        project = next(row['id'] for row in self.get('/project').json() if row['slug'] == slug) if slug else None

        def read(base, operation, arguments):
            return self.client.post(f'/api{base}/operations/{operation}', json=arguments, headers={'origin': ORIGIN}).json()
        return {
            'task': read(base, 'tasks_get', {'task_id': task_id}),
            'timeline': read('/root', 'timeline_view', {
                'scope': 'global', 'item': {**item, 'project_id': project}, 'history': True, 'newest': True, 'limit': 50}),
            'related': read(base, 'relationships_list', {
                'item': item, 'direction': 'both', 'include_archived': False, 'limit': 50}),
            'assignees': read(base, 'assignees_list', {}),
            'record_types': read('/root', 'tasks_config_get', {})}

    def same(self, view, single):
        for part, answer in view.items():
            with self.subTest(part):
                self.assertEqual({**answer, 'request_id': None}, {**single[part], 'request_id': None})

    def test_each_part_is_what_its_own_read_answers(self):
        slug = self.project()
        for project in (None, slug):
            task, other = self.task('Shown', project), self.task('Related', project)
            if project:  # on a Global Task the owner writes to the coordinator instead
                self.call('tasks_comment', {'task_id': task['id'], 'text': 'A word'}, project)
            self.call('relationships_create', {'source': {'type': 'task', 'id': task['id']}, 'target': {'type': 'task', 'id': other['id']},
                                               'role': 'concerns', 'context': ''}, project)
            self.waiting(task, project)
            self.call('tasks_assign', {'task_id': task['id'], 'assignee_ids': [SERVICE.created['owner_principal_id']]}, project,
                      self.singly(task['id'], project)['task']['data']['task']['revision'])
            view, single = self.view(task['id'], project).json(), self.singly(task['id'], project)
            self.assertIsNone(view.pop('record_types'))
            self.assertIn('etag', self.view(task['id'], project).headers)
            self.same(view, single)
            self.assertEqual({answer['status'] for answer in view.values()}, {'ok'})
            self.assertIn(other['id'], [edge['target']['id'] for edge in view['related']['data']['items']])
            self.sql("UPDATE tasks SET fields_json=json_set(fields_json,'$.\"$task\"',json('{\"record_type\":\"lead\"}')) WHERE id=?", task['id'])
            typed = self.view(task['id'], project)
            self.same(typed.json(), self.singly(task['id'], project))
            self.assertIsNotNone(typed.json()['record_types'])
            self.assertNotIn('etag', typed.headers)

    def test_a_task_of_another_place_is_refused_as_its_own_read_refuses_it(self):
        slug, other = self.project(), self.project()
        task = self.task('Elsewhere', slug)
        view = self.view(task['id'], other)
        self.assertEqual(view.json()['task']['error']['code'], 'not_found')
        self.assertEqual(view.json()['assignees']['status'], 'ok')
        self.assertNotIn('etag', view.headers)
        single = self.singly(task['id'], other)
        self.same({name: part for name, part in view.json().items() if part}, single)
        self.same({name: part for name, part in self.view(task['id']).json().items() if part}, self.singly(task['id']))
        self.assertEqual(self.get('/root/task-view?task_id=x&project=nowhere').status_code, 404)
        self.assertEqual(self.get('/root/task-view').status_code, 422)
        self.assertEqual(self.get('/root/task-view?task_id=x', authorization='Bearer x').status_code, 403)

    def test_a_part_that_fails_leaves_the_others(self):
        task, within = self.task('Half'), self.runtime.application.read_within

        def failing(context, operation, arguments, uow):
            if operation == 'timeline_view':
                raise RuntimeError('broken')
            return within(context, operation, arguments, uow)
        with mock.patch.object(self.runtime.application, 'read_within', failing), self.assertLogs('qorqut.owner_task_view', 'ERROR'):
            view = self.view(task['id'])
        self.assertEqual(view.json()['timeline']['error']['code'], 'internal_error')
        self.assertEqual([view.json()[part]['status'] for part in ('task', 'related', 'assignees')], ['ok'] * 3)
        self.assertNotIn('etag', view.headers)

    def test_a_tag_answers_304_until_something_is_written_and_never_for_what_files_hold(self):
        slug = self.project()
        task, other = self.task('Tagged', slug), self.task('Other', slug)
        changes = {
            'a comment': lambda: self.call('tasks_comment', {'task_id': task['id'], 'text': 'New'}, slug),
            'a relation': lambda: self.call('relationships_create', {
                'source': {'type': 'task', 'id': task['id']}, 'target': {'type': 'task', 'id': other['id']},
                'role': 'related_to', 'context': ''}, slug),
            'the related Task': lambda: self.sql('UPDATE tasks SET title=? WHERE id=?', 'Renamed', other['id']),
            'a question': lambda: self.waiting(task, slug)}
        for name, change in changes.items():
            with self.subTest(name):
                tag = self.view(task['id'], slug).headers['etag']
                self.assertEqual(self.view(task['id'], slug, tag).status_code, 304)
                change()
                self.assertEqual(self.view(task['id'], slug, tag).status_code, 200)
        self.sql("UPDATE relationships SET to_type='material' WHERE to_id=?", other['id'])
        self.assertNotIn('etag', self.view(task['id'], slug).headers)


class StartTests(ScreenCase):
    def start(self, parts, agent=None):
        answer = self.get('/root/start?parts=' + ','.join(parts) + (f'&agent={agent}' if agent else ''))
        self.assertEqual(answer.status_code, 200, answer.text)
        self.assertEqual(answer.headers['cache-control'], 'private, no-store')
        position, *lines, end = [json.loads(line) for line in answer.text.splitlines()]
        self.assertEqual(end, {'end': True})
        changes = self.runtime.changes
        self.assertEqual(position, {'part': 'position', 'body': {'seq': changes.position(), 'nonce': changes.nonce}})
        return lines

    @staticmethod
    def bare(body):
        return {**body, 'request_id': None} if isinstance(body, dict) else body

    def test_each_part_is_what_its_route_answers(self):
        with self.runtime.database.read() as uow:
            agent = uow.connection.execute("SELECT agent_id FROM agent_profiles LIMIT 1").fetchone()[0]
        lines = {line['part']: line for line in self.start(start.PARTS, agent)}
        self.assertEqual(lines.keys(), start.PARTS.keys())
        due = lines.pop('reminders-due')
        self.assertIsNone(due['path'])
        single = self.call('schedules_list', {'shape': 'reminder', 'due': True, 'limit': 100,
                                              'recipient_id': SERVICE.created['owner_principal_id']})
        self.assertEqual((due['status'], due['body']['data']), (200, single))
        for name, line in lines.items():
            with self.subTest(name):
                self.assertEqual(line['path'], start.PARTS[name].format(agent=agent))
                single = self.get(line['path'])
                self.assertEqual((line['status'], line['etag']), (single.status_code, single.headers.get('etag')))
                self.assertEqual(self.bare(line['body']), self.bare(single.json()))
                self.assertEqual(self.get(line['path'], **{'if-none-match': line['etag'] or ''}).status_code,
                                 304 if line['etag'] else line['status'])
        self.assertEqual({lines[name]['status'] for name in ('session', 'project', 'agents', 'attention-queue', 'signoffs')}, {200})

    def test_unknown_names_are_skipped_and_a_refused_part_leaves_the_others(self):
        lines = self.start(['nothing', 'session', 'chat', 'session', 'work', 'project'], '0' * 8 + '-0000-0000-0000-' + '0' * 12)
        self.assertEqual({line['part']: line['status'] == 200 for line in lines}, {'session': True, 'chat': False, 'project': True})
        self.assertEqual(self.start([]), [])

    def test_without_an_agent_it_is_the_coordinators_chat(self):
        with mock.patch('qorqut.management.identity.configured_ordubashy', lambda uow: 'a' * 8 + '-aaaa-aaaa-aaaa-' + 'a' * 12):
            self.assertEqual([line['path'] for line in self.start(['chat'])],
                             ['/root/agents/aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa/chat?limit=30'])
        with mock.patch('qorqut.management.identity.configured_ordubashy', lambda uow: None):
            chat, = self.start(['chat'])
        self.assertEqual((chat['path'], chat['status'], chat['body']['status']), (None, 404, 'error'))

    def test_it_refuses_whom_the_routes_refuse(self):
        self.assertEqual(self.get('/root/start?parts=session', authorization='Bearer x').status_code, 403)
        self.assertEqual(self.get('/root/start?parts=session', origin='http://elsewhere.example').status_code, 403)
        self.assertEqual(self.get('/root/start?parts=chat&agent=../../project').status_code, 422)

    def stream(self, parts, answer, listen):
        """Runs the whole service on one request that takes gzip, with ``answer(name)`` before each part; ``listen(lines,
        leave)`` sees all complete lines whenever something arrives."""
        unpack, text, arrived, left = zlib.decompressobj(31), [], [], anyio.Event
        opened = http.HTTPAPI.answer

        async def held(api, visit):
            if visit.of_owner:
                await answer('/' + '/'.join(visit.parts))
            return await opened(api, visit)

        async def run():
            gone = left()

            async def receive():
                await gone.wait()
                return {'type': 'http.disconnect'}

            async def send(message):
                if message['type'] == 'http.response.start':
                    self.assertIn((b'content-encoding', b'gzip'), [(name.lower(), value) for name, value in message['headers']])
                    return
                text.append(unpack.decompress(message.get('body', b'')))
                arrived[:] = [json.loads(line) for line in b''.join(text).splitlines()]
                listen(arrived, gone.set)
            with anyio.fail_after(20):
                await self.app({
                    'type': 'http', 'asgi': {'version': '3.0', 'spec_version': '2.3'}, 'http_version': '1.1', 'method': 'GET',
                    'scheme': 'http', 'path': '/api/root/start', 'raw_path': b'/api/root/start', 'root_path': '',
                    'query_string': ('parts=' + ','.join(parts)).encode(), 'client': ('127.0.0.1', 1), 'server': ('127.0.0.1', 18765),
                    'headers': [(b'host', b'127.0.0.1:18765'), (b'accept-encoding', b'gzip')]}, receive, send)
        with mock.patch.object(http.HTTPAPI, 'answer', held):
            anyio.run(run)
        return arrived

    def test_lines_arrive_one_by_one_and_at_most_four_parts_are_begun_at_once(self):
        begun, state = [], {}

        async def answer(path):
            begun.append(path)
            if path == '/project':  # the first part is held until the line of a later one has arrived
                state['release'] = anyio.Event()
                await state['release'].wait()

        def listen(lines, leave):
            if lines[1:] and 'release' in state:
                state.setdefault('first', [line.get('part') for line in lines])
                state['release'].set()
        names = ['project', 'session', 'testing-mode', 'display-preferences', 'onboarding', 'extensions']
        before = self.counted()
        lines = self.stream(names, answer, listen)
        self.assertNotIn('project', state['first'])
        self.assertEqual(begun, [start.PARTS[name] for name in names])
        self.assertEqual({line['part'] for line in lines[1:-1]}, set(names))
        self.assertEqual(lines[-1], {'end': True})
        after = self.counted()
        self.assertEqual(after['count'], before.get('count', 0) + 1)
        self.assertGreater(after['units'], before.get('units', 0) + 1)

        together, most = [], []

        async def slow(path):
            together.append(path)
            most.append(len(together))
            await anyio.sleep(0.05)
            together.remove(path)
        self.stream(names, slow, lambda lines, leave: None)
        self.assertEqual(max(most), start.AT_ONCE)

    def counted(self):
        rows = self.get('/root/perf').json()['data']['routes']
        return next((row for row in rows if row['pattern'] == '/api/root/start'), {})

    def test_no_part_is_begun_for_a_browser_that_left(self):
        begun = []

        async def answer(path):
            begun.append(path)
            await anyio.sleep(0.05 * len(begun))
        names = [name for name in start.PARTS if name not in start.OF_AGENT | {'reminders-due'}]
        lines = self.stream(names, answer, lambda lines, leave: leave() if lines[1:] else None)
        self.assertLess(len(begun), 7)
        self.assertNotIn({'end': True}, lines)
