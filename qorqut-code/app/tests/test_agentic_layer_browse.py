"""Owner-only browsing and expected-hash editing of a real temporary agentic layer."""
import hashlib
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import no_real_clients  # noqa: F401
from qorqut.transport.http import HTTPAPI
from qorqut_agentic import AgenticLayer
from qorqut_agentic.errors import GitError
from qorqut_operations.contracts import InvocationContext, Principal, new_id
from private_thread_runtime import build_runtime
from starlette.applications import Starlette
from starlette.routing import Route
from starlette.testclient import TestClient


class AgenticLayerBrowseTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        self.layer = AgenticLayer.initialize(base / 'layer', base / 'layer-state',
            git_user={'name': 'Test', 'email': 'test@example.invalid'})
        self.path = 'plugins/demo/skills/greeting/SKILL.md'
        self.protected = 'roles/role/README.md'
        manifest = ('schema_version: 1\nid: demo\nname: Demo\ndescription: Demo\n'
                    'native: {owner: extension, extension: demo-extension}\nentries: []\n')
        role_manifest = 'schema_version: 1\nid: role\nname: Role\ndescription: Role\nentries: []\n'
        for path, content in [(self.path, b'---\nname: greeting\n---\n- hello\n'),
                              ('plugins/demo/agentic.yaml', manifest.encode()),
                              ('plugins/demo/image.bin', b'\xff\xfe'),
                              (self.protected, b'protected\n'), ('roles/role/agentic.yaml', role_manifest.encode()),
                              ('user-preferences/style.md', b'preferences\n')]:
            target = self.layer.root / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)
        (self.layer.root / 'packages').mkdir(exist_ok=True)
        (self.layer.root / 'packages' / 'hidden.txt').write_text('not displayed')
        self.layer.history.git.run(['add', '-A'])
        self.layer.history.git.run(['commit', '-q', '-m', 'Initial'])
        runtime = build_runtime(base)
        self.addCleanup(runtime.database.close)
        runtime.agentic_layer = self.layer
        runtime.require_authority = lambda: None
        runtime.policy = SimpleNamespace(context_for=lambda principal_id, **kwargs:
            runtime.owner if principal_id == runtime.owner.principal_id else
            InvocationContext(Principal(principal_id, 'human'), source='dashboard'))
        runtime.registry = runtime.application.registry
        self.runtime = runtime
        self.principal = runtime.owner.principal
        authentication = SimpleNamespace(installation_owner=lambda: (self.principal,))
        origins = SimpleNamespace(validate=lambda *args, **kwargs: None)
        api = HTTPAPI(runtime, authentication, origins)
        async def handler(request):
            return await api(request)
        self.client = TestClient(Starlette(routes=[Route('/api/{path:path}', handler, methods=['GET', 'POST'])]))
        self.addCleanup(self.client.close)

    def read(self, path):
        return self.client.get('/api/root/agentic-layer/file', params={'path': path})

    def save(self, path, content, expected):
        return self.client.post('/api/root/agentic-layer/file', json={'path': path, 'content': content, 'expected_sha256': expected})

    def create(self, path, content):
        return self.client.post('/api/root/agentic-layer/file/create', json={'path': path, 'content': content})

    def delete(self, path, expected):
        return self.client.post('/api/root/agentic-layer/file/delete', json={'path': path, 'expected_sha256': expected})

    def test_tree_and_files_show_only_five_areas_and_correct_flags(self):
        result = self.client.get('/api/root/agentic-layer/tree')
        self.assertEqual(result.status_code, 200, result.text)
        areas = result.json()['data']['areas']
        self.assertEqual([a['name'] for a in areas], ['roles', 'operations', 'overseer', 'plugins', 'user-preferences'])
        self.assertEqual([a['protected'] for a in areas], [True, True, True, False, False])
        def walk(nodes):
            for item in nodes:
                yield item
                yield from walk(item.get('children', []))
        items = {item['path']: item for item in walk(areas)}
        self.assertNotIn('packages/hidden.txt', items)
        self.assertEqual(items['plugins/demo']['extension'], 'demo-extension')
        self.assertTrue(items[self.path]['editable'])
        self.assertFalse(items[self.protected]['editable'])
        self.assertFalse(items['plugins/demo/image.bin']['text'])
        info = self.read(self.path).json()['data']
        self.assertEqual(info['extension'], 'demo-extension')
        self.assertEqual(info['content'], '---\nname: greeting\n---\n- hello\n')
        binary = self.read('plugins/demo/image.bin').json()['data']
        self.assertFalse(binary['text'])
        self.assertNotIn('content', binary)

    def test_edit_is_attributed_committed_and_changes_the_catalog_revision(self):
        before = self.read(self.path).json()['data']
        revision = self.layer.catalog.revision()['catalog_revision']
        content = before['content'] + '\nEdited by the owner.\n'
        answer = self.save(self.path, content, before['sha256'])
        self.assertEqual(answer.status_code, 200, answer.text)
        self.assertEqual(answer.json()['data']['sha256'], hashlib.sha256(content.encode()).hexdigest())
        self.assertEqual(self.read(self.path).json()['data']['content'], content)
        self.assertNotEqual(revision, self.layer.catalog.revision()['catalog_revision'])
        self.assertTrue(self.layer.history.status()['clean'])
        latest = self.layer.history.log(limit=1, include_files=True)['commits'][0]
        self.assertEqual(latest['subject'], 'Owner edit: ' + self.path)
        self.assertEqual([f['path'] for f in latest['files']], [self.path])
        with self.layer.changes.ctx.store.reader() as conn:
            row = conn.execute("SELECT actor_id, actor_kind, reason FROM changes WHERE kind='apply' ORDER BY sequence DESC LIMIT 1").fetchone()
        self.assertEqual(tuple(row), (self.runtime.owner.principal_id, 'human', 'Owner edit in the dashboard'))

    def test_conflict_protected_invalid_manifest_and_unsafe_paths_are_refused(self):
        original = self.read(self.path).json()['data']
        first = self.save(self.path, original['content'] + 'First\n', original['sha256'])
        self.assertEqual(first.status_code, 200, first.text)
        conflict = self.save(self.path, 'Stale', original['sha256'])
        self.assertEqual(conflict.status_code, 409, conflict.text)
        self.assertEqual(conflict.json()['error']['details']['conflicts'][0]['current_sha256'], first.json()['data']['sha256'])
        locked = self.read(self.protected).json()['data']
        self.assertEqual(self.save(self.protected, 'no', locked['sha256']).status_code, 403)
        manifest_path = 'plugins/demo/agentic.yaml'
        manifest = self.read(manifest_path).json()['data']
        invalid = self.save(manifest_path, 'schema_version: [\n', manifest['sha256'])
        self.assertEqual(invalid.status_code, 422, invalid.text)
        self.assertEqual(self.read(manifest_path).json()['data']['sha256'], manifest['sha256'])
        for path in ('../secret', 'plugins/demo/../../secret', '.git/config', 'packages/hidden.txt'):
            with self.subTest(path=path):
                self.assertIn(self.read(path).status_code, (404, 422))
                self.assertIn(self.save(path, 'no', '0' * 64).status_code, (403, 404, 422))
        self.assertEqual(self.save('plugins/demo/image.bin', 'no', '0' * 64).status_code, 422)
        self.assertTrue(self.layer.history.status()['clean'])

    def test_only_the_dashboard_installation_owner_can_reach_the_surface(self):
        self.assertEqual(self.client.get('/api/root/agentic-layer/tree', headers={'Authorization': ''}).status_code, 403)
        self.assertEqual(self.client.post('/api/root/agentic-layer/file', json={}, headers={'Authorization': 'Bearer token'}).status_code, 403)
        for action in ('create', 'delete'):
            self.assertEqual(self.client.post('/api/root/agentic-layer/file/' + action, json={},
                                             headers={'Authorization': 'Bearer token'}).status_code, 403)
        self.principal = Principal(new_id(), 'human')
        self.assertEqual(self.client.get('/api/root/agentic-layer/tree').status_code, 403)
        self.assertEqual(self.create('user-preferences/new.md', 'new').status_code, 403)
        self.assertEqual(self.delete(self.path, '0' * 64).status_code, 403)

    def test_create_and_delete_are_committed(self):
        path = 'user-preferences/scoped/skills/role/example/new.md'
        content = 'Owner rules.\n'
        result = self.create(path, content)
        self.assertEqual(result.status_code, 200, result.text)
        sha = hashlib.sha256(content.encode()).hexdigest()
        self.assertEqual(result.json()['data'], {'sha256': sha})
        self.assertEqual((self.layer.root / path).read_text(), content)
        self.assertTrue(self.layer.history.status()['clean'])
        latest = self.layer.history.log(limit=1, include_files=True)['commits'][0]
        self.assertEqual(latest['subject'], 'Owner create: ' + path)
        self.assertEqual([f['path'] for f in latest['files']], [path])
        conflict = self.create(path, 'other')
        self.assertEqual(conflict.status_code, 409, conflict.text)
        self.assertEqual(conflict.json()['error']['code'], 'revision_conflict')
        wrong = self.delete(path, '0' * 64)
        self.assertEqual(wrong.status_code, 409, wrong.text)
        self.assertEqual(wrong.json()['error']['code'], 'revision_conflict')
        result = self.delete(path, sha)
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(result.json()['data'], {'deleted': True})
        self.assertFalse((self.layer.root / path).exists())
        self.assertTrue(self.layer.history.status()['clean'])
        latest = self.layer.history.log(limit=1, include_files=True)['commits'][0]
        self.assertEqual(latest['subject'], 'Owner delete: ' + path)
        self.assertEqual([f['path'] for f in latest['files']], [path])
        missing = self.delete(path, sha)
        self.assertEqual(missing.status_code, 404, missing.text)
        self.assertEqual(missing.json()['error']['code'], 'not_found')

    def test_plugin_create_and_binary_delete(self):
        path = 'plugins/demo/notes/new.md'
        result = self.create(path, 'new note')
        self.assertEqual(result.status_code, 200, result.text)
        binary = 'plugins/demo/image.bin'
        sha = hashlib.sha256(b'\xff\xfe').hexdigest()
        result = self.delete(binary, sha)
        self.assertEqual(result.status_code, 200, result.text)
        self.assertFalse((self.layer.root / binary).exists())
        self.assertTrue(self.layer.history.status()['clean'])

    def test_commit_failure_rolls_back_files_and_index(self):
        git = self.layer.history.git
        run = git.run
        def fail_commit(args, **kwargs):
            if args[0] == 'commit':
                raise GitError('simulated commit failure after staging')
            return run(args, **kwargs)
        binary = 'plugins/demo/image.bin'
        new = 'user-preferences/scoped/skills/new.md'
        os.chmod(self.layer.root / binary, 0o600)
        unrelated = 'user-preferences/staged.md'
        (self.layer.root / unrelated).write_text('staged content')
        run(['add', '--', unrelated])
        staged = run(['ls-files', '--stage', '--', unrelated]).stdout
        head = self.layer.history._head()
        original = self.read(self.path).json()['data']
        for action in ('edit', 'create', 'delete'):
            with self.subTest(action=action), patch.object(git, 'run', side_effect=fail_commit):
                if action == 'edit':
                    result = self.save(self.path, 'new content', original['sha256'])
                elif action == 'create':
                    result = self.create(new, 'new content')
                else:
                    result = self.delete(binary, hashlib.sha256(b'\xff\xfe').hexdigest())
                self.assertEqual(result.status_code, 500, result.text)
                self.assertIn('nothing was changed', result.json()['error']['message'])
                self.assertEqual((self.layer.root / self.path).read_text(), original['content'])
                self.assertFalse((self.layer.root / new).exists())
                self.assertEqual((self.layer.root / binary).read_bytes(), b'\xff\xfe')
                self.assertEqual((self.layer.root / binary).stat().st_mode & 0o7777, 0o600)
                self.assertEqual(self.layer.history._head(), head)
                self.assertEqual(run(['ls-files', '--stage', '--', unrelated]).stdout, staged)
                self.assertFalse(run(['status', '--porcelain=v1', '--', self.path, new, binary]).stdout)

    def test_rollback_size_limit_for_edit_and_delete(self):
        git = self.layer.history.git
        run = git.run
        limit = 16 * 1024 * 1024
        for size in (limit, limit + 1):
            path = f'user-preferences/size-{size}.md'
            original = b'x' * size
            target = self.layer.root / path
            target.write_bytes(original)
            os.chmod(target, 0o600)
            run(['add', '--', path])
            run(['commit', '-q', '-m', 'Add size fixture'])
            head = self.layer.history._head()
            sha = hashlib.sha256(original).hexdigest()
            attempts = []
            def fail_commit(args, **kwargs):
                if args[0] == 'commit':
                    attempts.append(args)
                    raise GitError('simulated commit failure after staging')
                return run(args, **kwargs)
            for action in ('edit', 'delete'):
                with self.subTest(size=size, action=action), patch.object(git, 'run', side_effect=fail_commit):
                    attempts.clear()
                    result = self.save(path, 'replacement', sha) if action == 'edit' else self.delete(path, sha)
                    self.assertEqual(result.status_code, 500 if size == limit else 422, result.text)
                    self.assertEqual(bool(attempts), size == limit)
                    self.assertEqual(target.read_bytes(), original)
                    self.assertEqual(target.stat().st_mode & 0o7777, 0o600)
                    self.assertEqual(self.layer.history._head(), head)
                    self.assertFalse(run(['status', '--porcelain=v1', '--', path]).stdout)

    def test_bookkeeping_failure_after_commit_returns_success(self):
        binary = 'plugins/demo/image.bin'
        new = 'user-preferences/scoped/skills/new.md'
        original = self.read(self.path).json()['data']
        for action in ('edit', 'create', 'delete'):
            with self.subTest(action=action), patch.object(self.layer.changes, 'link_commit',
                                                            side_effect=RuntimeError('bookkeeping failed')):
                if action == 'edit':
                    result = self.save(self.path, 'new content', original['sha256'])
                elif action == 'create':
                    result = self.create(new, 'new content')
                else:
                    result = self.delete(binary, hashlib.sha256(b'\xff\xfe').hexdigest())
                self.assertEqual(result.status_code, 200, result.text)
                self.assertTrue(self.layer.history.status()['clean'])
        self.assertEqual((self.layer.root / self.path).read_text(), 'new content')
        self.assertEqual((self.layer.root / new).read_text(), 'new content')
        self.assertFalse((self.layer.root / binary).exists())

    def test_uncommitted_target_is_refused_before_writing(self):
        path = self.layer.root / self.path
        original = path.read_bytes()
        sha = hashlib.sha256(original).hexdigest()
        path.write_bytes(b'external edit')
        for staged in (False, True):
            if staged:
                self.layer.history.git.run(['add', '--', self.path])
            for result in (self.save(self.path, 'editor', sha), self.delete(self.path, sha)):
                self.assertEqual(result.status_code, 409, result.text)
                self.assertEqual(result.json()['error']['code'], 'revision_conflict')
                self.assertEqual(result.json()['error']['message'], 'This file has uncommitted changes in the layer')
            self.assertEqual(path.read_bytes(), b'external edit')
        new = 'user-preferences/untracked.md'
        (self.layer.root / new).write_text('untracked')
        result = self.create(new, 'editor')
        self.assertEqual(result.status_code, 409, result.text)
        self.assertEqual(result.json()['error']['code'], 'revision_conflict')
        self.assertEqual((self.layer.root / new).read_text(), 'untracked')

    def test_ignored_existing_create_never_journals_or_deletes(self):
        path = 'user-preferences/style-local.md'
        (self.layer.root / 'user-preferences/.gitignore').write_text('style-local.md\n')
        target = self.layer.root / path
        target.write_text('same content')
        self.assertEqual(self.read(path).status_code, 200)
        result = self.create(path, 'same content')
        self.assertEqual(result.status_code, 409, result.text)
        self.assertEqual(result.json()['error']['message'], 'A file already exists at this path')
        self.assertFalse((self.layer.catalog.ctx.store.state_dir / 'editor-commit.json').exists())
        self.assertEqual(self.read(path).status_code, 200)
        self.assertEqual(target.read_text(), 'same content')

    def test_a_file_that_git_ignores_is_never_changed_or_lost(self):
        path, missing = 'user-preferences/style-local.md', 'user-preferences/other-local.md'
        (self.layer.root / 'user-preferences/.gitignore').write_text('*-local.md\n')
        target = self.layer.root / path
        target.write_text('mine')
        sha = hashlib.sha256(b'mine').hexdigest()
        for result in (self.delete(path, sha), self.save(path, 'changed', sha), self.create(missing, 'new')):
            self.assertEqual(result.status_code, 422, result.text)
            self.assertIn('Git ignores', result.json()['error']['message'])
        self.assertEqual(target.read_text(), 'mine')
        self.assertFalse((self.layer.root / missing).exists())

    def test_create_and_delete_validate_paths_and_content(self):
        for path in (self.protected, 'packages/hidden.txt'):
            with self.subTest(path=path):
                self.assertEqual(self.create(path, 'new').status_code, 403)
                self.assertEqual(self.delete(path, '0' * 64).status_code, 403)
        for path in ('../secret', 'plugins/demo/../../secret', '.git/config'):
            with self.subTest(path=path):
                self.assertEqual(self.create(path, 'new').status_code, 422)
                self.assertEqual(self.delete(path, '0' * 64).status_code, 422)
        for content in ('', '  \n', None, 2):
            with self.subTest(content=repr(content)):
                result = self.create('user-preferences/new.md', content)
                self.assertEqual(result.status_code, 422, result.text)
                self.assertEqual(result.json()['error']['code'], 'validation_error')
        result = self.client.post('/api/root/agentic-layer/file/create',
                                  content=b'{"path":"user-preferences/new.md","content":"\\ud800"}',
                                  headers={'content-type': 'application/json'})
        self.assertEqual(result.status_code, 422, result.text)
        self.assertEqual(result.json()['error']['code'], 'validation_error')
        self.assertTrue(self.layer.history.status()['clean'])
