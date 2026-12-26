"""Filesystem boundaries, owner authority and live project badges for the Files pane."""
import asyncio
import hashlib
import json
import os
import shutil
import subprocess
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
from qorqut.file_viewer.text_edits import apply_text_edits
from qorqut.transport.http import HTTPAPI
from qorqut.composition.assembly import host_assembly
from qorqut.service.changes import ChangeFeed
from qorqut.signoffs.ports import HostExecution, HostPeers, HostTasks, HostReferences
from qorqut_operations.contracts import DomainError, InvocationContext, Principal, new_id
from qorqut_operations.signoffs import ABSENT, SignoffPorts, SignoffService
from qorqut_operations.storage.database import Database
from qorqut_operations.storage.locks import LockPaths

PNG_DOT = bytes.fromhex('89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c4890000000a49444154789c6300010000050001')
# An HTML page with one editable run of its own text, a run of only whitespace, and text in title, style and script.
PAGE_SOURCE = ('<!doctype html>\n<html lang="en">\n<head>\n<meta charset="utf-8">\n<title>A page</title>\n'
               '<style>body{color:#111}</style>\n</head>\n<body>\n<h1 class="title">Hello there</h1>\n'
               '<p>Text &amp; more</p>\n<script>var a = 1;</script>\n</body>\n</html>\n')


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

    def test_search_finds_files_and_folders_by_name_and_leaves_system_files_out_until_asked(self):
        for name in ['projects/example/plans', 'projects/example/context', 'projects/example/agents/helper', 'agents/worker', 'notes', '.cache']:
            (self.root / name).mkdir(parents=True)
        for name in ['projects/example/plans/launch plan.md', 'projects/example/context/plan.md', 'projects/example/agents/helper/plan.md',
                     'projects/example/AGENTS.md', 'agents/worker/plan.md', 'notes/plan.txt', '.cache/plan.md', 'plan.md']:
            (self.root / name).write_text('note')
        paths = lambda text, hidden=False: {row['path'] for row in explorer.find(self.root, text, hidden)['entries']}
        self.assertEqual(paths('PLAN'), {'projects/example/plans', 'projects/example/plans/launch plan.md', 'notes/plan.txt'})
        self.assertEqual(paths('plan launch'), {'projects/example/plans/launch plan.md'})
        self.assertEqual(paths('notes/pl'), {'notes/plan.txt'})
        self.assertEqual(paths('agents.md'), set())
        self.assertTrue({'plan.md', '.cache/plan.md', 'agents/worker/plan.md', 'projects/example/context/plan.md'} <= paths('plan', True))
        for query in [[('q', 'a')], [('q', 'plan'), ('q', 'other')], [('q', 'plan'), ('path', 'notes')], [('q', 'plan'), ('hidden', 'yes')], []]:
            with self.subTest(query=query), self.assertRaises(DomainError):
                explorer.search_query(query)
        with patch.object(explorer, 'SEARCH_ENTRIES', 2):
            self.assertTrue(explorer.find(self.root, 'plan', False)['truncated'])

    @unittest.skipIf(sys.platform == "win32", "Creating a symbolic link needs a privilege on Windows")
    def test_search_never_follows_a_link(self):
        outside = Path(self.temp.name) / 'outside'
        outside.mkdir()
        (outside / 'private plan.txt').write_text('outside root')
        (self.root / 'projects').mkdir()
        (self.root / 'projects/linked').symlink_to(outside, target_is_directory=True)
        (self.root / 'projects/plan.txt').symlink_to(outside / 'private plan.txt')
        self.assertEqual(explorer.find(self.root, 'plan', True)['entries'], [])
        self.assertEqual(explorer.find(self.root, 'linked', True)['entries'], [])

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
            with self.assertRaises(DomainError):
                asyncio.run(api.files_route(request, None, ['search']))

    def test_search_matches_only_the_names_of_projects_the_owner_may_see(self):
        with self.db.transaction() as uow:
            uow.connection.execute("UPDATE projects SET name='Quiet harbour' WHERE slug IN ('example','archived','denied')")
        result = explorer.search(self.viewer, [('q', 'harbour')])
        self.assertEqual([(row['path'], row['project']['name']) for row in result['entries']], [('projects/example', 'Quiet harbour')])
        # A folder stays findable by its own name, as in a listing, but says nothing about a project the owner cannot see.
        self.assertIsNone(next(row for row in explorer.search(self.viewer, [('q', 'denied')])['entries'])['project'])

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

    def preview(self, path):
        return self.viewer.content(self.viewer.selector([('path', path)]))

    def test_a_markdown_image_next_to_the_file_is_embedded_as_a_data_uri(self):
        notes = self.root / 'projects/example/notes'
        (notes / 'pic.png').write_bytes(PNG_DOT)
        (notes / 'guide.md').write_text('A dot: ![a dot](pic.png)\n', encoding='utf-8')
        preview = self.preview('projects/example/notes/guide.md')
        self.assertEqual(preview['kind'], 'markdown')
        self.assertIn('<img src="data:image/png;base64,', preview['html'])
        self.assertEqual(preview['images'], {'inlined': 1, 'unavailable': 0, 'historical': False})
        # Source stays the file's own bytes.
        self.assertEqual(preview['text'], 'A dot: ![a dot](pic.png)\n')

    def test_a_remote_markdown_image_is_shown_only_as_its_alt_text(self):
        notes = self.root / 'projects/example/notes'
        (notes / 'guide.md').write_text('![a remote picture](https://example.com/pic.png)\n', encoding='utf-8')
        html = self.preview('projects/example/notes/guide.md')['html']
        self.assertNotIn('<img', html)
        self.assertIn('a remote picture', html)

    def test_a_missing_markdown_image_is_shown_only_as_its_alt_text(self):
        notes = self.root / 'projects/example/notes'
        (notes / 'guide.md').write_text('![not here](missing.png)\n', encoding='utf-8')
        preview = self.preview('projects/example/notes/guide.md')
        self.assertNotIn('<img', preview['html'])
        self.assertIn('not here', preview['html'])
        self.assertEqual(preview['images']['unavailable'], 1)

    def test_a_saved_version_embeds_no_markdown_images(self):
        from qorqut.file_viewer import previews
        # The saved version of a managed document is previewed without an opener, exactly as the service passes it here.
        (self.root / 'projects/example/notes/pic.png').write_bytes(PNG_DOT)
        text = 'A dot: ![a dot](pic.png)\n'
        preview = previews.build_preview('guide.md', text.encode(), truncated=False, size=len(text),
            base_dir='projects/example/notes',
            embed_images=lambda html: self.viewer._embed_images(html, 'projects/example/notes/guide.md', historical=True))
        self.assertEqual(preview['images'], {'inlined': 0, 'unavailable': 1, 'historical': True})
        self.assertNotIn('<img', preview['html'])
        self.assertNotIn('data:image/', preview['html'])
        self.assertIn('a dot', preview['html'])

    def test_raw_html_in_a_markdown_file_is_still_not_rendered(self):
        notes = self.root / 'projects/example/notes'
        (notes / 'guide.md').write_text('Text <img src="pic.png" onerror="alert(1)"> and <script>alert(1)</script>\n',
                                        encoding='utf-8')
        html = self.preview('projects/example/notes/guide.md')['html']
        self.assertNotIn('<img', html)
        self.assertNotIn('<script', html)
        self.assertIn('&lt;img', html)
        self.assertIn('&lt;script', html)


class ContentEditTests(unittest.TestCase):
    """Editing one file in a project's own content folder: what is editable, the hash check and the commit."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / 'operations'
        self.root.mkdir()
        self.viewer = FileViewer(NS(root=self.root, database=None, domains=None), lambda _: None)
        self.piece = self.root / 'projects/alpha/content/launch'
        self.piece.mkdir(parents=True)
        self.brief = self.piece / 'brief.md'
        self.brief.write_text('# Brief\n\nHello.\n', encoding='utf-8')
        self.path = 'projects/alpha/content/launch/brief.md'

    def file(self, relative, text='# Plan\n\nA plan.\n'):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding='utf-8')
        return path

    def selector(self, path):
        return self.viewer.selector([('path', path)])

    def metadata(self, path, managed=None):
        # The registered-document badge needs a full instance; only its presence matters for editing.
        with patch.object(FileViewer, 'managed_for_path', return_value=managed), \
                patch.object(FileViewer, '_managed', return_value=None):
            return self.viewer.metadata(self.selector(path))

    def content(self, path, managed=None):
        with patch.object(FileViewer, 'managed_for_path', return_value=managed):
            return self.viewer.content(self.selector(path))

    def save(self, path, text, expected, managed=None):
        with patch.object(FileViewer, 'managed_for_path', return_value=managed):
            return self.viewer.save(self.selector(path), text, expected)

    def digest(self, path):
        return hashlib.sha256(path.read_bytes()).hexdigest()

    def assertNotEditable(self, path, managed=None):
        for answer in (self.metadata(path, managed), self.content(path, managed)):
            self.assertFalse(answer['editable'], path)
            self.assertIsNone(answer['sha256'], path)

    def test_a_text_or_markdown_file_in_a_projects_content_folder_is_editable_with_its_hash(self):
        for relative in ['projects/alpha/content/launch/brief.md',
                         'projects/alpha/content/launch/notes/plan.md',                        # deeper below content/
                         'projects/alpha/subprojects/child/content/site/page.md',              # a subproject's own folder
                         'projects/alpha/subprojects/child/subprojects/grandchild/content/site/page.md',
                         'projects/alpha/content/launch/readme.txt']:
            self.file(relative)
            with self.subTest(relative=relative):
                expected = self.digest(self.root / relative)
                meta = self.metadata(relative)
                self.assertTrue(meta['editable'])
                self.assertEqual(meta['sha256'], expected)
                self.assertEqual(meta['edit_modes'], ['text'])
                payload = self.content(relative)
                self.assertTrue(payload['editable'])
                self.assertEqual(payload['sha256'], expected)
                self.assertEqual(payload['edit_modes'], ['text'])

    def test_a_file_outside_a_projects_content_folder_is_not_editable(self):
        for relative in ['projects/alpha/notes/brief.md',                   # a project note
                         'projects/alpha/content/brief.md',                 # content/ with no piece folder
                         'projects/alpha/code/content/launch/brief.md',     # content/ below another folder
                         'projects/alpha/notes/content/launch/brief.md',
                         'projects/alpha/code/repo/content/x/y.md',         # a checkout's own content folder
                         'projects/brief.md',                               # not a project's file
                         'agents/ordubashy/brief.md',                       # an agent workspace
                         'notes/brief.md']:
            self.file(relative)
            with self.subTest(relative=relative):
                self.assertNotEditable(relative)

    def test_editable_place_answers_none_and_never_raises_for_every_shape(self):
        from qorqut.file_viewer.paths import editable_place
        for relative in ['', 'projects', 'projects/a', 'projects/a/content', 'projects/a/content/p',
                         'projects/a/subprojects', 'projects/a/subprojects/b',          # ends after a subproject's name
                         'projects/a/subprojects/b/content',
                         'projects/a/subprojects/b/subprojects/c',                       # ends in a subproject pair
                         'projects/a/subprojects/b/subprojects/c/subprojects/d',
                         'projects/a/subprojects/b/subprojects/c/subprojects/d/subprojects',
                         'projects/a/subprojects/b/subprojects/c/content']:
            with self.subTest(relative=relative):
                self.assertIsNone(editable_place(relative))
        self.assertEqual(editable_place('projects/a/subprojects/b/subprojects/c/content/launch/brief.md'),
                         ('projects/a/subprojects/b/subprojects/c/content/launch', 'brief.md'))

    def test_a_hidden_name_below_content_is_not_editable(self):
        for relative in ['projects/alpha/content/launch/.git/config',
                         'projects/alpha/content/launch/.gitignore',
                         'projects/alpha/content/launch/.env',
                         'projects/alpha/content/launch/.notes/plan.md']:
            self.file(relative)
            with self.subTest(relative=relative):
                self.assertNotEditable(relative)
                with self.assertRaises(DomainError) as raised:
                    self.save(relative, 'Overwritten.\n', self.digest(self.root / relative))
                self.assertEqual(raised.exception.code, 'forbidden')
                self.assertEqual((self.root / relative).read_text(encoding='utf-8'), '# Plan\n\nA plan.\n')

    def test_an_html_file_is_editable_as_page_text_and_as_source(self):
        relative = 'projects/alpha/content/launch/page.html'
        self.file(relative, '<h1>Hi</h1>\n')
        expected = self.digest(self.root / relative)
        for answer in (self.metadata(relative), self.content(relative)):
            self.assertTrue(answer['editable'])
            self.assertEqual(answer['sha256'], expected)
            self.assertEqual(answer['edit_modes'], ['page_text', 'text'])
        # The textarea still replaces the whole source of an HTML file.
        answer = self.save(relative, '<h1>Edited</h1>\n', expected)
        self.assertEqual((self.root / relative).read_text(encoding='utf-8'), '<h1>Edited</h1>\n')
        self.assertEqual(answer['sha256'], self.digest(self.root / relative))

    def test_a_file_larger_than_one_mib_or_than_a_whole_preview_is_not_editable(self):
        from qorqut.file_viewer import previews, service
        self.assertEqual(service.EDIT_BYTES, min(1024 * 1024, previews.PREVIEW_BYTES))   # The smaller of the two holds.
        self.file('projects/alpha/content/launch/big.md', 'a' * (1024 * 1024 + 1))
        self.file('projects/alpha/content/launch/exact.md', 'a' * (1024 * 1024))
        self.file('projects/alpha/content/launch/cut.md', 'a' * (previews.PREVIEW_BYTES + 1))   # Just over the preview limit.
        self.assertNotEditable('projects/alpha/content/launch/big.md')
        self.assertNotEditable('projects/alpha/content/launch/cut.md')
        self.assertTrue(self.metadata('projects/alpha/content/launch/exact.md')['editable'])

    @unittest.skipIf(sys.platform == "win32", "Windows needs a privilege for a file symlink, so the case cannot be set up")
    def test_a_symlinked_file_is_refused_rather_than_offered_for_editing(self):
        (self.root / 'projects/alpha/content/launch/linked.md').symlink_to(self.brief)
        for call in (lambda: self.metadata('projects/alpha/content/launch/linked.md'),
                     lambda: self.save('projects/alpha/content/launch/linked.md', 'Edited.\n', self.digest(self.brief))):
            with self.assertRaises(DomainError) as raised:
                call()
            self.assertEqual(raised.exception.code, 'symlink_not_followed')
        self.assertEqual(self.brief.read_text(encoding='utf-8'), '# Brief\n\nHello.\n')

    def test_a_registered_document_is_not_editable(self):
        managed = {'id': 'document', 'project_id': None}
        self.assertNotEditable(self.path, managed)
        with self.assertRaises(DomainError) as raised:
            self.save(self.path, 'Edited.\n', self.digest(self.brief), managed)
        self.assertEqual(raised.exception.code, 'forbidden')
        self.assertEqual(self.brief.read_text(encoding='utf-8'), '# Brief\n\nHello.\n')

    def test_a_saved_version_is_not_editable(self):
        from qorqut.file_viewer.paths import Selector
        saved = {'history_version': 1, 'author_id': 'owner', 'author_name': 'Owner', 'content_sha256': 'a' * 64,
                 'created_at': '2026-01-01T00:00:00Z'}
        with patch.object(FileViewer, 'document', return_value=({'id': 'document', 'project_id': None}, None, self.path)), \
                patch.object(FileViewer, '_managed', return_value=None), \
                patch.object(FileViewer, '_saved_version', return_value=saved):
            answer = self.viewer.metadata(Selector(document_id='document', version=1))
        self.assertEqual((answer['current'], answer['editable'], answer['sha256'], answer['edit_modes']),
                         (False, False, None, []))

    def test_save_writes_the_new_text_keeps_the_mode_and_answers_the_new_hash(self):
        os.chmod(self.brief, 0o640)
        self.addCleanup(os.chmod, self.brief, 0o600)
        answer = self.save(self.path, 'Edited by the owner.\n', self.digest(self.brief))
        self.assertEqual(self.brief.read_text(encoding='utf-8'), 'Edited by the owner.\n')
        self.assertEqual(answer['sha256'], hashlib.sha256('Edited by the owner.\n'.encode()).hexdigest())
        self.assertEqual(answer['size'], len('Edited by the owner.\n'.encode()))
        self.assertEqual(os.stat(self.brief).st_mode & 0o777, 0o640)
        # The saved file is the one the page now reads, and its hash is the one the next save is checked against.
        self.assertEqual(self.metadata(self.path)['sha256'], answer['sha256'])
        self.assertEqual((answer['committed'], answer['version']), (False, None))     # This piece folder has no .git.

    def test_a_save_of_the_same_text_writes_nothing_and_commits_nothing(self):
        before = self.brief.stat().st_mtime_ns
        answer = self.save(self.path, '# Brief\n\nHello.\n', self.digest(self.brief))
        self.assertTrue(answer['unchanged'])
        self.assertEqual((answer['committed'], answer['version']), (False, None))
        self.assertEqual(answer['sha256'], self.digest(self.brief))
        self.assertEqual(self.brief.stat().st_mtime_ns, before)     # Byte-identical text: the file is not rewritten.

    @unittest.skipIf(shutil.which('git') is None, "Git is not installed")
    def test_a_save_of_the_same_text_in_a_repository_makes_no_commit_and_logs_nothing(self):
        subprocess.run(['git', 'init', '-q'], cwd=self.piece, check=True, capture_output=True)
        self.addCleanup(shutil.rmtree, self.piece / '.git', True)
        subprocess.run(['git', 'add', '--', 'brief.md'], cwd=self.piece, check=True, capture_output=True)
        subprocess.run(['git', '-c', 'user.name=Setup', '-c', 'user.email=setup@example.invalid', '-c', 'commit.gpgsign=false',
                        'commit', '-q', '-m', 'The brief as it was'], cwd=self.piece, check=True, capture_output=True)
        with self.assertNoLogs('qorqut.file_viewer.content_edit', level='WARNING'):
            answer = self.save(self.path, '# Brief\n\nHello.\n', self.digest(self.brief))
        self.assertTrue(answer['unchanged'])
        self.assertEqual(subprocess.run(['git', 'log', '--format=%s'], cwd=self.piece, check=True, capture_output=True,
                                        text=True).stdout.splitlines(), ['The brief as it was'])

    @unittest.skipIf(shutil.which('git') is None, "Git is not installed")
    def test_an_inherited_repository_variable_cannot_move_the_commit(self):
        elsewhere = Path(self.temp.name) / 'elsewhere'
        elsewhere.mkdir()
        for folder in (self.piece, elsewhere):
            subprocess.run(['git', 'init', '-q'], cwd=folder, check=True, capture_output=True)
        self.addCleanup(shutil.rmtree, self.piece / '.git', True)
        self.addCleanup(shutil.rmtree, elsewhere / '.git', True)
        inherited = {'GIT_DIR': str(elsewhere / '.git'), 'GIT_WORK_TREE': str(elsewhere),
                     'GIT_INDEX_FILE': str(elsewhere / '.git' / 'index'), 'GIT_COMMON_DIR': str(elsewhere / '.git')}
        with patch.dict(os.environ, inherited):
            answer = self.save(self.path, 'Committed in the piece folder.\n', self.digest(self.brief))
        self.assertTrue(answer['committed'])
        self.assertEqual(subprocess.run(['git', 'log', '-1', '--format=%s'], cwd=self.piece, check=True,
                                        capture_output=True, text=True).stdout.strip(), 'Owner edit: brief.md')
        landed = subprocess.run(['git', 'log', '--format=%s'], cwd=elsewhere, capture_output=True, text=True)
        self.assertEqual(landed.stdout.strip(), '')                 # Nothing was committed in the other repository.

    def test_a_wrong_expected_hash_is_a_conflict_and_writes_nothing(self):
        with self.assertRaises(DomainError) as raised:
            self.save(self.path, 'Overwritten.\n', 'b' * 64)
        self.assertEqual(raised.exception.code, 'conflict')
        self.assertEqual(self.brief.read_text(encoding='utf-8'), '# Brief\n\nHello.\n')

    def test_a_path_outside_the_editable_area_is_forbidden_and_writes_nothing(self):
        paths = {relative: self.file(relative, 'Kept.\n') for relative in [
            'projects/alpha/notes/brief.md', 'projects/alpha/content/brief.md', 'agents/ordubashy/brief.md']}
        for relative, path in paths.items():
            with self.subTest(relative=relative), self.assertRaises(DomainError) as raised:
                self.save(relative, 'Overwritten.\n', self.digest(path))
            self.assertEqual(raised.exception.code, 'forbidden')
            self.assertEqual(path.read_text(encoding='utf-8'), 'Kept.\n')

    def test_a_text_that_is_not_a_string_or_is_too_large_is_refused(self):
        expected = self.digest(self.brief)
        for text in (12, 'a' * (1024 * 1024 + 1)):
            with self.subTest(text=type(text).__name__), self.assertRaises(DomainError) as raised:
                self.save(self.path, text, expected)
            self.assertEqual(raised.exception.code, 'validation_error')
        self.assertEqual(self.brief.read_text(encoding='utf-8'), '# Brief\n\nHello.\n')

    def test_a_missing_file_is_never_created(self):
        missing = 'projects/alpha/content/launch/missing.md'
        with self.assertRaises(DomainError) as raised:
            self.save(missing, 'New.\n', 'c' * 64)
        self.assertEqual(raised.exception.code, 'not_found')
        self.assertFalse((self.root / missing).exists())

    @unittest.skipIf(shutil.which('git') is None, "Git is not installed")
    def test_a_piece_folder_with_its_own_repository_gets_a_commit_by_the_owner(self):
        subprocess.run(['git', 'init', '-q'], cwd=self.piece, check=True, capture_output=True)
        self.addCleanup(shutil.rmtree, self.piece / '.git', True)
        setup = ['git', '-c', 'user.name=Setup', '-c', 'user.email=setup@example.invalid', '-c', 'commit.gpgsign=false']
        subprocess.run(['git', 'add', '--', 'brief.md'], cwd=self.piece, check=True, capture_output=True)
        subprocess.run([*setup, 'commit', '-q', '-m', 'The brief as it was'], cwd=self.piece, check=True, capture_output=True)
        answer = self.save(self.path, 'Committed edit.\n', self.digest(self.brief))
        self.assertTrue(answer['committed'])
        self.assertEqual((self.piece / 'brief.md').read_text(encoding='utf-8'), 'Committed edit.\n')
        log = subprocess.run(['git', 'log', '-1', '--format=%an%x00%s%x00%h'], cwd=self.piece, check=True,
                             capture_output=True, text=True).stdout.strip().split('\x00')
        self.assertEqual(log[:2], ['Owner', 'Owner edit: brief.md'])
        self.assertEqual(answer['version'], log[2])
        # The owner's text is what the new commit holds, on top of the one before it.
        self.assertEqual(subprocess.run(['git', 'show', 'HEAD:brief.md'], cwd=self.piece, check=True,
                                        capture_output=True, text=True).stdout, 'Committed edit.\n')
        self.assertEqual(subprocess.run(['git', 'log', '--format=%s'], cwd=self.piece, check=True, capture_output=True,
                                        text=True).stdout.splitlines(), ['Owner edit: brief.md', 'The brief as it was'])

    @unittest.skipIf(sys.platform == "win32", "The check reads a directory named .git, which this test makes directly")
    def test_a_failing_git_leaves_the_save_successful(self):
        (self.piece / '.git').mkdir()
        from qorqut.file_viewer import content_edit
        with patch.object(content_edit.subprocess, 'run', side_effect=FileNotFoundError('git')), \
                self.assertLogs('qorqut.file_viewer.content_edit', level='WARNING') as logged:
            answer = self.save(self.path, 'Saved without a commit.\n', self.digest(self.brief))
        self.assertEqual((self.piece / 'brief.md').read_text(encoding='utf-8'), 'Saved without a commit.\n')
        self.assertEqual((answer['committed'], answer['version']), (False, None))
        self.assertEqual(len(logged.records), 1)

    def test_the_save_route_writes_the_text_and_answers_the_new_hash(self):
        api = HTTPAPI.__new__(HTTPAPI)
        api.runtime = NS(root=self.root, database=None, domains=None)

        def post(body, headers=((b'content-type', b'application/json'),)):
            payload = json.dumps(body).encode()
            async def receive():
                return {'type': 'http.request', 'body': payload, 'more_body': False}
            request = Request({'type': 'http', 'method': 'POST', 'path': '/api/root/files/save', 'query_string': b'',
                               'headers': list(headers), 'qorqut.request_id': 'example'}, receive)
            return asyncio.run(api.files_route(request, None, ['save']))

        with patch.object(FileViewer, 'managed_for_path', return_value=None):
            response = post({'path': self.path, 'text': 'Through the route.\n', 'expected_sha256': self.digest(self.brief)})
        self.assertEqual(response.headers['cache-control'], 'private, no-store')
        data = json.loads(response.body)['data']
        self.assertEqual(data['sha256'], hashlib.sha256('Through the route.\n'.encode()).hexdigest())
        self.assertEqual(self.brief.read_text(encoding='utf-8'), 'Through the route.\n')
        # A body without the page's hash is refused before anything is written.
        with self.assertRaises(DomainError) as raised:
            post({'path': self.path, 'text': 'Overwritten.\n'})
        self.assertEqual(raised.exception.code, 'validation_error')
        self.assertEqual(self.brief.read_text(encoding='utf-8'), 'Through the route.\n')


class PageTextEditTests(unittest.TestCase):
    """Changing only the text runs of an HTML page: which runs count, how an edit names one, and the save itself."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / 'operations'
        self.root.mkdir()
        self.viewer = FileViewer(NS(root=self.root, database=None, domains=None), lambda _: None)
        self.piece = self.root / 'projects/alpha/content/launch'
        self.piece.mkdir(parents=True)
        self.page = self.piece / 'index.html'
        self.page.write_text(PAGE_SOURCE, encoding='utf-8', newline='')
        self.path = 'projects/alpha/content/launch/index.html'

    def selector(self, path):
        return self.viewer.selector([('path', path)])

    def write(self, relative, text):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding='utf-8', newline='')
        return path

    def digest(self, path):
        return hashlib.sha256(path.read_bytes()).hexdigest()

    def save(self, path, expected, *, edits=None, text=None, managed=None):
        # The registered-document badge needs a full instance; only its presence matters for editing.
        with patch.object(FileViewer, 'managed_for_path', return_value=managed):
            return self.viewer.save(self.selector(path), text, expected, edits=edits)

    def metadata(self, path):
        with patch.object(FileViewer, 'managed_for_path', return_value=None), \
                patch.object(FileViewer, '_managed', return_value=None):
            return self.viewer.metadata(self.selector(path))

    def content(self, path):
        with patch.object(FileViewer, 'managed_for_path', return_value=None):
            return self.viewer.content(self.selector(path))

    def test_one_run_changes_and_every_other_byte_stays_the_same(self):
        before, after = PAGE_SOURCE.split('Hello there')
        edited = apply_text_edits(PAGE_SOURCE, [{'old': 'Hello there', 'occurrence': 1, 'new': 'Goodbye'}])
        self.assertEqual(edited, before + 'Goodbye' + after)
        # Every tag, attribute, script and style outside the replaced span is byte for byte the same.
        self.assertEqual(edited.replace('Goodbye', 'Hello there'), PAGE_SOURCE)

    def test_an_entity_matches_its_decoded_text(self):
        source = '<p>a &amp; b</p><p>it&#39;s</p><p>x&nbsp;y</p>'
        for old, new, expected in [('a & b', 'c', '<p>c</p><p>it&#39;s</p><p>x&nbsp;y</p>'),
                                   ("it's", 'ok', '<p>a &amp; b</p><p>ok</p><p>x&nbsp;y</p>'),
                                   ('x\u00a0y', 'z', '<p>a &amp; b</p><p>it&#39;s</p><p>z</p>')]:
            with self.subTest(old=old):
                self.assertEqual(apply_text_edits(source, [{'old': old, 'occurrence': 1, 'new': new}]), expected)

    def test_the_second_of_two_equal_runs_is_named_by_occurrence(self):
        source = '<p>Same</p><p>Same</p><p>Same</p>'
        self.assertEqual(apply_text_edits(source, [{'old': 'Same', 'occurrence': 2, 'new': 'Other'}]),
                         '<p>Same</p><p>Other</p><p>Same</p>')
        self.assertEqual(apply_text_edits(source, [{'old': 'Same', 'occurrence': 1, 'new': 'Other'}]),
                         '<p>Other</p><p>Same</p><p>Same</p>')
        # Two runs are two edits, each with the text and the occurrence it has in the original source.
        self.assertEqual(apply_text_edits(source, [{'old': 'Same', 'occurrence': 3, 'new': 'Last'},
                                                   {'old': 'Same', 'occurrence': 1, 'new': 'First'}]),
                         '<p>First</p><p>Same</p><p>Last</p>')

    def test_text_in_script_style_and_title_is_never_matched(self):
        source = '<title>Title</title><style>p{color:red}</style><script>var a = 1;</script><p>Body</p>'
        for old in ['Title', 'p{color:red}', 'var a = 1;']:
            with self.subTest(old=old), self.assertRaises(DomainError) as raised:
                apply_text_edits(source, [{'old': old, 'occurrence': 1, 'new': 'x'}])
            self.assertEqual(raised.exception.code, 'conflict')
        self.assertEqual(apply_text_edits(source, [{'old': 'Body', 'occurrence': 1, 'new': 'Text'}]),
                         '<title>Title</title><style>p{color:red}</style><script>var a = 1;</script><p>Text</p>')

    def test_a_new_text_with_markup_characters_is_escaped(self):
        self.assertEqual(apply_text_edits('<p>a</p>', [{'old': 'a', 'occurrence': 1, 'new': '<b> & c'}]),
                         '<p>&lt;b&gt; &amp; c</p>')

    def test_a_crlf_source_matches_a_newline_in_the_old_text(self):
        source = '<p>one\r\ntwo</p>\r\n<p>three</p>'
        self.assertEqual(apply_text_edits(source, [{'old': 'one\ntwo', 'occurrence': 1, 'new': 'one\ntwo\nthree'}]),
                         '<p>one\ntwo\nthree</p>\r\n<p>three</p>')

    def test_unmatched_edits_are_a_conflict_and_nothing_is_written(self):
        before = self.digest(self.page)
        for edits in ([{'old': 'missing', 'occurrence': 1, 'new': 'x'}],
                      [{'old': 'Hello there', 'occurrence': 2, 'new': 'x'}],
                      [{'old': 'Hello there', 'occurrence': 1, 'new': 'a'},
                       {'old': 'Hello there', 'occurrence': 1, 'new': 'b'}]):
            with self.subTest(edits=edits), self.assertRaises(DomainError) as raised:
                self.save(self.path, before, edits=edits)
            self.assertEqual(raised.exception.code, 'conflict')
            self.assertEqual(raised.exception.message, "The page's text could not be matched; reload the file and try again.")
            self.assertEqual(self.page.read_bytes(), PAGE_SOURCE.encode('utf-8'))

    def test_a_malformed_edit_list_is_refused_and_nothing_is_written(self):
        before = self.digest(self.page)
        for edits in ([], 'edits', [{'old': 'Hello there', 'occurrence': 1, 'new': 'x'}] * 201,
                      [{'old': 'Hello there', 'occurrence': 1, 'new': ''}],
                      [{'old': 'Hello there', 'occurrence': 1, 'new': '  \n '}],
                      [{'old': 'Hello there', 'occurrence': 1, 'new': 'x' * 20_001}],
                      [{'old': 'Hello there', 'occurrence': 0, 'new': 'x'}],
                      [{'old': 'Hello there', 'occurrence': 1}],
                      [{'old': 12, 'occurrence': 1, 'new': 'x'}],
                      [{'old': 'Hello there', 'occurrence': 1, 'new': 12}]):
            with self.subTest(edits=str(edits)[:60]), self.assertRaises(DomainError) as raised:
                self.save(self.path, before, edits=edits)
            self.assertEqual(raised.exception.code, 'validation_error')
            self.assertEqual(self.page.read_bytes(), PAGE_SOURCE.encode('utf-8'))

    def test_edits_are_refused_for_a_file_that_is_not_an_html_page(self):
        for relative, text in [('projects/alpha/content/launch/brief.md', '# Brief\n\nHello there\n'),
                               ('projects/alpha/content/launch/notes.txt', 'Hello there\n')]:
            path = self.write(relative, text)
            with self.subTest(relative=relative), self.assertRaises(DomainError) as raised:
                self.save(relative, self.digest(path), edits=[{'old': 'Hello there', 'occurrence': 1, 'new': 'x'}])
            self.assertEqual(raised.exception.code, 'validation_error')
            self.assertEqual(path.read_text(encoding='utf-8'), text)

    def test_a_save_with_edits_writes_the_page_and_answers_the_new_hash(self):
        before = PAGE_SOURCE.split('Hello there')[0] + 'Goodbye' + PAGE_SOURCE.split('Hello there')[1]
        answer = self.save(self.path, self.digest(self.page),
                           edits=[{'old': 'Hello there', 'occurrence': 1, 'new': 'Goodbye'}])
        self.assertEqual(self.page.read_text(encoding='utf-8'), before)
        self.assertEqual(answer['size'], len(before.encode('utf-8')))
        self.assertEqual(answer['sha256'], hashlib.sha256(before.encode('utf-8')).hexdigest())
        self.assertEqual((answer['committed'], answer['version']), (False, None))
        # The file the page now reads is the edited one, and its hash is the one the next save is checked against.
        self.assertEqual(self.metadata(self.path)['sha256'], answer['sha256'])

    def test_a_stale_page_is_a_conflict_and_edits_are_not_written(self):
        with self.assertRaises(DomainError) as raised:
            self.save(self.path, 'b' * 64, edits=[{'old': 'Hello there', 'occurrence': 1, 'new': 'Goodbye'}])
        self.assertEqual(raised.exception.code, 'conflict')
        self.assertEqual(self.page.read_bytes(), PAGE_SOURCE.encode('utf-8'))

    def test_a_save_that_changes_no_text_writes_nothing(self):
        before = self.page.stat().st_mtime_ns
        answer = self.save(self.path, self.digest(self.page),
                           edits=[{'old': 'Hello there', 'occurrence': 1, 'new': 'Hello there'}])
        self.assertTrue(answer['unchanged'])
        self.assertEqual((answer['committed'], answer['version']), (False, None))
        self.assertEqual(self.page.stat().st_mtime_ns, before)

    def test_a_text_save_of_an_html_file_still_replaces_the_whole_source(self):
        answer = self.save(self.path, self.digest(self.page), text='<h1>Whole.</h1>\n')
        self.assertEqual(self.page.read_text(encoding='utf-8'), '<h1>Whole.</h1>\n')
        self.assertEqual(answer['sha256'], self.digest(self.page))

    def test_a_save_names_exactly_one_of_text_and_edits(self):
        expected = self.digest(self.page)
        for arguments in ({}, {'text': '<p>x</p>', 'edits': [{'old': 'Hello there', 'occurrence': 1, 'new': 'x'}]}):
            with self.subTest(arguments=arguments), self.assertRaises(DomainError) as raised:
                self.viewer.save(self.selector(self.path), arguments.get('text'), expected, edits=arguments.get('edits'))
            self.assertEqual(raised.exception.code, 'validation_error')
        self.assertEqual(self.page.read_bytes(), PAGE_SOURCE.encode('utf-8'))

    def test_the_save_route_takes_edits_and_answers_like_a_text_save(self):
        api = HTTPAPI.__new__(HTTPAPI)
        api.runtime = NS(root=self.root, database=None, domains=None)
        body = {'path': self.path, 'expected_sha256': self.digest(self.page),
                'edits': [{'old': 'Hello there', 'occurrence': 1, 'new': 'Through the route'}]}
        payload = json.dumps(body).encode()

        async def receive():
            return {'type': 'http.request', 'body': payload, 'more_body': False}
        request = Request({'type': 'http', 'method': 'POST', 'path': '/api/root/files/save', 'query_string': b'',
                           'headers': [(b'content-type', b'application/json')], 'qorqut.request_id': 'example'}, receive)
        with patch.object(FileViewer, 'managed_for_path', return_value=None):
            response = asyncio.run(api.files_route(request, None, ['save']))
        self.assertEqual(response.headers['cache-control'], 'private, no-store')
        self.assertIn('Through the route', self.page.read_text(encoding='utf-8'))
        self.assertEqual(json.loads(response.body)['data']['sha256'], self.digest(self.page))

    @unittest.skipIf(shutil.which('git') is None, "Git is not installed")
    def test_a_save_with_edits_commits_in_the_piece_folders_repository(self):
        subprocess.run(['git', 'init', '-q'], cwd=self.piece, check=True, capture_output=True)
        self.addCleanup(shutil.rmtree, self.piece / '.git', True)
        setup = ['git', '-c', 'user.name=Setup', '-c', 'user.email=setup@example.invalid', '-c', 'commit.gpgsign=false']
        subprocess.run(['git', 'add', '--', 'index.html'], cwd=self.piece, check=True, capture_output=True)
        subprocess.run([*setup, 'commit', '-q', '-m', 'The page as it was'], cwd=self.piece, check=True, capture_output=True)
        answer = self.save(self.path, self.digest(self.page),
                           edits=[{'old': 'Hello there', 'occurrence': 1, 'new': 'Goodbye'}])
        self.assertTrue(answer['committed'])
        log = subprocess.run(['git', 'log', '-1', '--format=%an%x00%s%x00%h'], cwd=self.piece, check=True,
                             capture_output=True, text=True).stdout.strip().split('\x00')
        self.assertEqual(log[:2], ['Owner', 'Owner edit: index.html'])
        self.assertEqual(answer['version'], log[2])
        self.assertIn('Goodbye', subprocess.run(['git', 'show', 'HEAD:index.html'], cwd=self.piece, check=True,
                                                capture_output=True, text=True).stdout)
        self.assertEqual(subprocess.run(['git', 'log', '--format=%s'], cwd=self.piece, check=True, capture_output=True,
                                        text=True).stdout.splitlines(), ['Owner edit: index.html', 'The page as it was'])

    def test_edit_modes_say_how_a_file_of_each_kind_is_edited(self):
        cases = [('notes.txt', 'A note.\n', ['text']),
                 ('brief.md', '# Brief\n', ['text']),
                 ('page.html', '<p>Hi</p>\n', ['page_text', 'text']),
                 ('table.csv', 'a,b\n1,2\n', [])]
        for name, text, modes in cases:
            relative = f'projects/alpha/content/launch/{name}'
            self.write(relative, text)
            with self.subTest(name=name):
                for answer in (self.metadata(relative), self.content(relative)):
                    self.assertEqual(answer['edit_modes'], modes)
                    self.assertEqual(answer['editable'], bool(modes))


if __name__ == '__main__':
    unittest.main()
