"""Filesystem boundaries, owner authority and live project badges for the Files pane."""
import asyncio
import json
import os
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import patch

from starlette.requests import Request

from qorqut.file_viewer import explorer, files
from qorqut.file_viewer.paths import normalize_path
from qorqut.file_viewer.service import FileViewer
from qorqut.transport.http import HTTPAPI
from qorqut.composition.assembly import host_assembly
from qorqut.service.changes import ChangeFeed
from qorqut.signoffs.ports import HostExecution, HostPeers, HostTasks, HostReferences
from qorqut_operations.contracts import DomainError, InvocationContext, Principal, new_id
from qorqut_operations.signoffs import ABSENT, SignoffPorts, SignoffService
from qorqut_operations.storage.database import Database
from qorqut_operations.storage.locks import LockPaths


class DirectoryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / 'operations'
        self.root.mkdir()
        self.roots = (str(self.root),)

    def read(self, **query):
        return explorer.listing(self.root, *explorer.query(list(query.items()), self.roots))

    def test_root_and_trailing_slashes_are_directory_only(self):
        self.assertEqual(explorer.query([('path', str(self.root) + '/')], self.roots)[0], '')
        self.assertEqual(explorer.query([('path', 'projects/./')], self.roots)[0], 'projects')
        for path in ['', 'projects/']:
            with self.assertRaises(DomainError):
                normalize_path(path, self.roots)

    def test_strict_query_rejects_traversal_outside_paths_and_ambiguous_queries(self):
        for path in ['../outside', 'projects/../../outside', '/etc', 'x\x00y', '%2e%2e/secret']:
            with self.subTest(path=path), self.assertRaises(DomainError):
                self.read(path=path)
        for query in [[('path', ''), ('path', 'a')], [('unknown', 'a')], [('hidden', 'yes')],
                      [('limit', '101')], [('limit', '9' * 5000)], [('cursor', 'nope')]]:
            with self.subTest(query=query), self.assertRaises(DomainError):
                explorer.query(query, self.roots)

    def test_an_absolute_path_spelled_the_way_this_system_spells_it(self):
        """Windows writes a drive with its root, or a UNC share, where the other systems write "/"."""
        with patch("qorqut_system.platform.family", return_value="windows"):
            self.assertEqual(normalize_path("C:\\ops\\projects\\alpha\\plan.md", ("C:\\ops",)), "projects/alpha/plan.md")
            self.assertEqual(normalize_path("C:/ops/docs/one.md", ("C:\\ops",)), "docs/one.md")
            self.assertEqual(normalize_path("c:\\ops\\docs\\one.md", ("C:\\ops",)), "docs/one.md")   # the drive is read without case
            with self.assertRaises(DomainError) as caught:
                normalize_path("D:\\elsewhere\\one.md", ("C:\\ops",))
            self.assertIn("outside the operations root", caught.exception.message)
            # A value that starts with "/" keeps the meaning it has on every system.
            with self.assertRaises(DomainError):
                normalize_path("/docs/one.md", ("C:\\ops",))

    def test_pages_are_sorted_complete_and_bound_to_folder_and_hidden_setting(self):
        for name in ['Beta', 'alpha']:
            (self.root / name).mkdir()
        for name in ['z.txt', 'A.md', 'a.md', '.hidden']:
            (self.root / name).write_text('note')
        if sys.platform == "win32":
            # A newline cannot be in a name on Windows at all: the refusal comes when the name is made, so a listing
            # never meets one.
            with self.assertRaises(OSError):
                (self.root / 'bad\nname').write_text('note')
        else:
            (self.root / 'bad\nname').write_text('note')
        # A.md and a.md are one file on a case-insensitive filesystem (the macOS default).
        notes = sorted(name for name in os.listdir(self.root) if name.casefold() == 'a.md')
        first = self.read(limit='2')
        self.assertEqual([row['name'] for row in first['entries']], ['alpha', 'Beta'])
        # The one name the listing skips is the one it cannot show, the newline name; Windows never makes it (above),
        # so nothing is skipped there. ``.hidden`` is left out on every system without being counted.
        self.assertEqual((first['total'], first['skipped']), (3 + len(notes), 0 if os.name == "nt" else 1))
        page, names = first, []
        while True:
            names.extend(row['name'] for row in page['entries'])
            if not page['next_cursor']:
                break
            page = self.read(limit='2', cursor=page['next_cursor'])
        self.assertEqual(names, ['alpha', 'Beta', *notes, 'z.txt'])
        self.assertEqual(self.read(hidden='1')['total'], 4 + len(notes))
        for options in [{'path':'alpha'}, {'hidden':'1'}]:
            with self.assertRaises(DomainError):
                self.read(cursor=first['next_cursor'], **options)

    @unittest.skipIf(sys.platform == "win32", "Windows has no named FIFO, so the special file this listing needs cannot be created")
    def test_links_and_special_files_are_listed_without_being_followed(self):
        outside = Path(self.temp.name) / 'outside'
        outside.mkdir()
        (outside / 'private.txt').write_text('outside root')
        (self.root / 'linked').symlink_to(outside, target_is_directory=True)
        os.mkfifo(self.root / 'pipe')
        self.assertEqual({row['name']:row['kind'] for row in self.read()['entries']}, {'linked':'symlink', 'pipe':'special'})
        for path in ['linked', 'linked/child']:
            with self.assertRaises(DomainError) as error:
                self.read(path=path)
            self.assertEqual(error.exception.code, 'symlink_not_followed')
        with self.assertRaises(DomainError):
            self.read(path='pipe')

    def test_component_replaced_by_a_link_during_open_cannot_escape(self):
        (self.root / 'folder').mkdir()
        outside = Path(self.temp.name) / 'outside'
        outside.mkdir()
        original = files._open
        def race(parent, name, flags):
            if name == 'folder':
                (self.root / 'folder').rename(self.root / 'old')
                (self.root / 'folder').symlink_to(outside, target_is_directory=True)
            return original(parent, name, flags)
        with patch.object(files, '_open', side_effect=race), self.assertRaises(DomainError) as error:
            self.read(path='folder')
        self.assertEqual(error.exception.code, 'symlink_not_followed')

    def test_scan_limit_is_an_error_rather_than_a_partial_listing(self):
        for i in range(3):
            (self.root / str(i)).touch()
        with patch.object(explorer, 'MAX_ENTRIES', 2), self.assertRaises(DomainError) as error:
            self.read(limit='1')
        self.assertEqual(error.exception.code, 'directory_too_large')


class ProjectBadgesTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.db = Database(self.root / 'state.sqlite', assembly=host_assembly(ChangeFeed())).initialize_target()
        self.addCleanup(self.db.close)
        self.owner, self.project, self.archived, self.denied = [new_id() for _ in range(4)]
        self.context = InvocationContext(Principal(self.owner, 'human'), source='dashboard',
            allowed_project_ids=frozenset({self.project, self.archived}), global_capabilities=frozenset({'read_global_context'}))
        with self.db.transaction() as uow:
            uow.repository('principals').insert({'id':self.owner, 'kind':'human', 'display_name':'Example owner'})
            uow.repository('installation').insert({'id':'service', 'installation_id':new_id(), 'owner_principal_id':self.owner})
            for identity, slug in [(self.project, 'example'), (self.archived, 'archived'), (self.denied, 'denied')]:
                (self.root / 'projects' / slug / 'notes').mkdir(parents=True)
                uow.repository('projects').insert({'id':identity, 'slug':slug, 'name':slug.title(), 'workspace':slug, 'config_json':{'one_liner':'Current project description'},
                    'archived_at':'2026-01-01T00:00:00Z' if identity == self.archived else None})
            for i, (status, archived, kind, snoozed) in enumerate([
                ('open', False, 'task', None), ('working', False, 'task', None),
                ('needs_input', False, 'task', '2099-01-01T00:00:00Z'),
                ('done', False, 'task', None), ('cancelled', False, 'task', None),
                ('open', True, 'task', None), ('open', False, 'story', None), ('open', False, 'email', None),
            ]):
                uow.repository('tasks', project_id=self.project).insert({'id':f't{i}', 'title':'Example task',
                    'created_by':self.owner, 'status':status, 'archived':archived, 'snoozed_until':snoozed,
                    'fields_json':{'$task':{'task_type':kind}}})
        ports = SignoffPorts(execution=HostExecution(), peers=HostPeers(), tasks=HostTasks(), references=HostReferences(),
            platform=ABSENT, email=ABSENT, management=ABSENT, focus=ABSENT)
        self.signoffs = SignoffService(self.db, ports, locks=LockPaths.under(self.root / 'locks'))
        self.signoffs.bind(NS(database=self.db, signoffs=self.signoffs, current_context=lambda ctx, uow:ctx))
        self.runtime = NS(root=self.root, database=self.db, signoffs=self.signoffs)
        self.viewer = FileViewer(self.runtime, lambda _:self.context)
        self.sequence = 0

    def signoff(self, **fields):
        self.sequence += 1
        values = dict(id=new_id(), review_project_id=self.project, review_scope_kind='project',
            proposer_principal_id=self.owner, operation_name='example', operation_version=1, proposal_revision=1,
            payload_hash='hash', change_set=b'{}', preview_json='{}', expected_targets_json='[]', policy_binding_json='{}',
            affected_scope_json='{"kind":"project"}', state='pending', updated_sequence=self.sequence,
            created_at='2026-01-01T00:00:00Z', updated_at='2026-01-01T00:00:00Z')
        values.update(fields)
        with self.db.transaction() as uow:
            uow.connection.execute(f"INSERT INTO signoffs ({','.join(values)}) VALUES ({','.join('?' for _ in values)})", list(values.values()))
        return values['id']

    def test_live_counts_use_task_type_lifecycle_scope_and_signoff_visibility(self):
        self.signoff()
        # The fixture helper takes overrides without relying on any production write path.
        for overrides in [dict(state='answered'), dict(review_project_id=self.denied),
                          dict(expected_targets_json=json.dumps([{'resource':{'project_id':self.denied}}]))]:
            self.signoff(**overrides)
        result = explorer.directory(self.viewer, [('path', 'projects')])
        projects = {row['name']:row['project'] for row in result['entries']}
        self.assertEqual(projects['example'], {'id':self.project, 'name':'Example', 'description':'Current project description',
            'open_tasks':3, 'signoffs':1, 'subprojects':0})
        self.assertIsNone(projects['archived'])
        self.assertIsNone(projects['denied'])
        nested = explorer.directory(self.viewer, [('path', 'projects/example/notes')])
        self.assertEqual(nested['project'], projects['example'])
        with self.db.transaction() as uow:
            uow.connection.execute("UPDATE tasks SET status='done' WHERE id='t0'")
        self.assertEqual(explorer.project_metadata(self.runtime, lambda _:self.context, {'example'})['example']['open_tasks'], 2)

    def test_pending_badges_exclude_superseded_and_management_routed_inputs(self):
        replacement = self.signoff()
        self.signoff(superseded_by_id=replacement)
        managed = self.signoff(category='input_request')
        self.signoffs.ports = replace(self.signoffs.ports, management=NS(
            coordinator=lambda *_:None, routing_for=lambda *_:None,
            managed_input_sql=f"s.id='{managed}'"))
        self.assertEqual(explorer.project_metadata(self.runtime, lambda _:self.context, {'example'})['example']['signoffs'], 1)

    def test_bearer_and_write_requests_are_refused_before_disk_access(self):
        api = HTTPAPI.__new__(HTTPAPI)
        for method, headers in [('GET', [(b'authorization', b'Bearer owner-token')]), ('POST', [])]:
            request = Request({'type':'http', 'method':method, 'path':'/api/root/files/directory', 'query_string':b'', 'headers':headers})
            with self.assertRaises(DomainError):
                asyncio.run(api.files_route(request, None, ['directory']))

    def test_owner_route_is_read_only_and_uncached(self):
        api = HTTPAPI.__new__(HTTPAPI)
        api.runtime = self.runtime
        api.context = lambda *_:(self.context, None)
        request = Request({'type':'http', 'method':'GET', 'path':'/api/root/files/directory',
            'query_string':b'path=projects', 'headers':[], 'qorqut.request_id':'example'})
        response = asyncio.run(api.files_route(request, None, ['directory']))
        self.assertEqual(response.headers['cache-control'], 'private, no-store')
        entries = json.loads(response.body)['data']['entries']
        self.assertEqual(next(row for row in entries if row['name'] == 'example')['project']['open_tasks'], 3)

    def metadata(self, path):
        # Managed-document lookup needs a full instance; these files are plain files.
        with patch.object(FileViewer, 'managed_for_path', return_value=None):
            return self.viewer.metadata(self.viewer.selector([('path', path)]))

    def pdf_route(self, path, action='pdf'):
        api = HTTPAPI.__new__(HTTPAPI)
        api.runtime = self.runtime
        api.context = lambda *_:(self.context, None)
        query = ('path=' + path).encode()
        request = Request({'type':'http', 'method':'GET', 'path':'/api/root/files/' + action,
            'query_string':query, 'headers':[], 'qorqut.request_id':'example'})
        return asyncio.run(api.files_route(request, None, [action]))

    def test_a_pdf_is_recognized_by_its_header_and_served_inline_for_the_browser_viewer(self):
        data = b'%PDF-1.7\n%\xe2\xe3\xcf\xd3\n1 0 obj\n<<>>\nendobj\n'
        (self.root / 'projects/example/notes/pitch v2.pdf').write_bytes(data)
        meta = self.metadata('projects/example/notes/pitch v2.pdf')
        self.assertEqual((meta['preview_kind'], meta['binary']), ('pdf', True))
        self.assertTrue(meta['urls']['pdf'].startswith('/api/root/files/pdf?'))
        response = self.pdf_route('projects/example/notes/pitch%20v2.pdf')
        self.assertEqual(response.media_type, 'application/pdf')
        self.assertTrue(response.headers['content-disposition'].startswith('inline; filename="pitch_v2.pdf"'))
        self.assertEqual(response.headers['content-security-policy'], "default-src 'none'")
        self.assertEqual(response.headers['cache-control'], 'private, no-store')
        async def body():
            return b''.join([chunk async for chunk in response.body_iterator])
        self.assertEqual(asyncio.run(body()), data)

    def test_an_html_file_is_served_as_a_sandboxed_page_with_its_local_images_embedded(self):
        png = bytes.fromhex('89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c4890000000a49444154789c6300010000050001')
        (self.root / 'projects/example/notes/pic.png').write_bytes(png)
        (self.root / 'projects/example/notes/page.html').write_bytes(b'<h1>Hi</h1><script>document.title="x"</script><img src="pic.png">')
        meta = self.metadata('projects/example/notes/page.html')
        self.assertTrue(meta['urls']['page'].startswith('/api/root/files/page?'))
        response = self.pdf_route('projects/example/notes/page.html', 'page')
        self.assertEqual(response.media_type, 'text/html; charset=utf-8')
        self.assertEqual(response.headers['content-disposition'], 'inline')
        # Scripts run, but in a unique origin: no allow-same-origin, no top navigation.
        self.assertEqual(response.headers['content-security-policy'], 'sandbox allow-scripts allow-forms allow-popups allow-modals')
        self.assertEqual(response.headers['cache-control'], 'private, no-store')
        async def body():
            return b''.join([chunk async for chunk in response.body_iterator]) if hasattr(response, 'body_iterator') else response.body
        page = asyncio.run(body()).decode()
        self.assertIn('<script>document.title="x"</script>', page)
        self.assertIn('src="data:image/png;base64,', page)
        self.assertEqual(response.headers['content-length'], str(len(page.encode())))

    def test_the_page_route_refuses_a_file_that_is_not_html(self):
        (self.root / 'projects/example/notes/notes.txt').write_bytes(b'<script>alert(1)</script>')
        with self.assertRaises(DomainError) as raised:
            self.pdf_route('projects/example/notes/notes.txt', 'page')
        self.assertEqual(raised.exception.code, 'validation_error')

    def test_the_pdf_route_refuses_a_file_that_only_has_a_pdf_name(self):
        (self.root / 'projects/example/notes/fake.pdf').write_bytes(b'<html><script>alert(1)</script></html>')
        meta = self.metadata('projects/example/notes/fake.pdf')
        self.assertNotEqual(meta['preview_kind'], 'pdf')
        with self.assertRaises(DomainError) as raised:
            self.pdf_route('projects/example/notes/fake.pdf')
        self.assertEqual(raised.exception.code, 'validation_error')

    def video_route(self, path, range_header=None):
        api = HTTPAPI.__new__(HTTPAPI)
        api.runtime = self.runtime
        api.context = lambda *_:(self.context, None)
        headers = [(b'range', range_header.encode())] if range_header else []
        request = Request({'type':'http', 'method':'GET', 'path':'/api/root/files/video',
            'query_string':('path=' + path).encode(), 'headers':headers, 'qorqut.request_id':'example'})
        return asyncio.run(api.files_route(request, None, ['video']))

    def video_body(self, response):
        async def body():
            return b''.join([chunk async for chunk in response.body_iterator])
        return asyncio.run(body())

    def test_a_video_is_recognized_by_signature_and_served_with_byte_ranges(self):
        from qorqut.file_viewer import previews
        mp4 = b'\x00\x00\x00\x20ftypisom' + bytes(range(256)) * 2
        self.assertEqual(previews.sniff('x.bin', mp4), 'video')
        self.assertEqual(previews.sniff('x.bin', b'\x1a\x45\xdf\xa3\x01\x00'), 'video')
        self.assertEqual(previews.build_preview('x.mp4', mp4, truncated=False, size=len(mp4)), {'kind': 'video', 'size': len(mp4)})
        (self.root / 'projects/example/notes/clip.mp4').write_bytes(mp4)
        meta = self.metadata('projects/example/notes/clip.mp4')
        self.assertEqual((meta['preview_kind'], meta['binary']), ('video', True))
        self.assertTrue(meta['urls']['video'].startswith('/api/root/files/video?'))
        path = 'projects/example/notes/clip.mp4'
        full = self.video_route(path)
        self.assertEqual((full.status_code, full.media_type), (200, 'video/mp4'))
        self.assertEqual(full.headers['accept-ranges'], 'bytes')
        self.assertEqual(full.headers['content-disposition'], 'inline')
        self.assertEqual(full.headers['content-security-policy'], "default-src 'none'; sandbox")
        self.assertEqual(self.video_body(full), mp4)
        part = self.video_route(path, 'bytes=0-99')
        self.assertEqual(part.status_code, 206)
        self.assertEqual(part.headers['content-range'], f'bytes 0-99/{len(mp4)}')
        self.assertEqual(part.headers['content-length'], '100')
        self.assertEqual(self.video_body(part), mp4[:100])
        tail = self.video_route(path, 'bytes=-10')
        self.assertEqual(tail.headers['content-range'], f'bytes {len(mp4) - 10}-{len(mp4) - 1}/{len(mp4)}')
        self.assertEqual(self.video_body(tail), mp4[-10:])
        open_ended = self.video_route(path, 'bytes=500-')
        self.assertEqual(self.video_body(open_ended), mp4[500:])
        bad = self.video_route(path, f'bytes={len(mp4)}-')
        self.assertEqual((bad.status_code, bad.headers['content-range']), (416, f'bytes */{len(mp4)}'))
        for ignored in ('bytes=0-1,5-6', 'items=0-1', 'bytes=abc'):
            self.assertEqual(self.video_route(path, ignored).status_code, 200)

    def test_the_video_route_refuses_a_file_that_only_has_a_video_name(self):
        (self.root / 'projects/example/notes/fake.mp4').write_bytes(b'<html><script>alert(1)</script></html>')
        self.assertNotEqual(self.metadata('projects/example/notes/fake.mp4')['preview_kind'], 'video')
        with self.assertRaises(DomainError) as raised:
            self.video_route('projects/example/notes/fake.mp4')
        self.assertEqual(raised.exception.code, 'validation_error')


if __name__ == '__main__':
    unittest.main()
