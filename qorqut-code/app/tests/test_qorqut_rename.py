"""Compatibility boundaries for installations and transcripts predating the rename."""
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import tarfile
from types import SimpleNamespace
import tomllib
import unittest
from unittest import mock

from qorqut.bootstrap.codex_config import configuration
from qorqut.native_chat.projection import _codex_result
from qorqut.service.main import transcript_capture_configuration
from qorqut.storage.recovery import _walk
from qorqut.storage.versioning import GitVersioner, public_path
from qorqut_operations.contracts import DomainError


class RenameCompatibilityTests(unittest.TestCase):
    def test_old_private_state_is_never_exported_as_authored_content(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name in ('.bazarlyk', '.qorqut'):
                (root / name).mkdir()
                (root / name / 'credential').write_text('private fixture')
                self.assertFalse(public_path('agents/worker/' + name + '/credential', []))
            (root / '.bazarlyk-interrupted').write_text('old partial private write')
            (root / '.qorqut-interrupted').write_text('new partial private write')
            (root / 'README.md').write_text('authored fixture')
            self.assertEqual([p.name for p in _walk(root)], ['README.md'])

    def test_pre_rename_capture_opt_out_survives_and_new_setting_wins(self):
        with mock.patch.dict(os.environ, {'BAZARLYK_CAPTURE_TRANSCRIPTS': 'false'}, clear=True):
            self.assertFalse(transcript_capture_configuration())
            os.environ['QORQUT_CAPTURE_TRANSCRIPTS'] = 'true'
            self.assertTrue(transcript_capture_configuration())

    def test_old_and_new_transcript_receipts_survive_but_foreign_servers_do_not(self):
        item = {'tool': 'send', 'status': 'completed', 'result': {'content': ['receipt']}}
        for server in ('bazarlyk', 'qorqut'):
            self.assertEqual(_codex_result({**item, 'server': server}, 'send'), ['receipt'])
            self.assertIsNone(_codex_result({**item, 'server': server, 'status': 'failed'}, 'send'))
        self.assertIsNone(_codex_result({**item, 'server': 'foreign'}, 'send'))

    def test_repreparation_retires_the_old_managed_server_and_keeps_foreign_servers(self):
        data, _ = configuration(workspace='/tmp/rename-fixture', endpoint='http://127.0.0.1:1096',
            header_command='headers', command='hook', snapshot_command='snapshot', protected=[], read_denied=[],
            preserved_servers={'bazarlyk': {'url': 'http://old.invalid'}, 'foreign': {'url': 'http://foreign.invalid'}})
        servers = tomllib.loads(data.decode())['mcp_servers']
        self.assertEqual(set(servers), {'qorqut', 'foreign'})
        self.assertEqual(servers['foreign']['url'], 'http://foreign.invalid')

    @unittest.skipIf(sys.platform == "win32", "a terminal server is an AF_UNIX socket under /tmp: a Unix path")
    def test_runtime_update_refuses_a_live_pre_rename_terminal(self):
        path = Path(__file__).parents[2] / 'tools/distribution/native_launch.py'
        spec = importlib.util.spec_from_file_location('rename_native_launch', path)
        launch = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(launch)
        # An older version's terminal server left its socket under .run/tmux-<uid>/; a live one blocks, a dead one does not.
        with tempfile.TemporaryDirectory(dir='/tmp') as directory:
            root = Path(directory)
            sockets = root / '.run' / 'tmux-1000'
            sockets.mkdir(parents=True)
            launch.require_no_terminal_agents(root)
            import socket
            server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            self.addCleanup(server.close)
            server.bind(str(sockets / 'bazarlyk'))
            server.listen(1)
            with self.assertRaisesRegex(ValueError, 'managed cutover'):
                launch.require_no_terminal_agents(root)

    @unittest.skipIf(sys.platform == "win32", "a terminal server is an AF_UNIX socket under /tmp: a Unix path")
    def test_runtime_update_in_terminals_mode_waits_for_running_terminals_and_does_not_name_the_cutover(self):
        path = Path(__file__).parents[2] / 'tools/distribution/native_launch.py'
        spec = importlib.util.spec_from_file_location('rename_native_launch_terminals', path)
        launch = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(launch)
        with tempfile.TemporaryDirectory(dir='/tmp') as directory:
            root = Path(directory)
            setting = root / launch.MODE_FILE
            setting.parent.mkdir(parents=True)
            setting.write_text('{"schema_version": 1, "mode": "terminal"}')
            tmux = root / 'bin/tmux'
            tmux.parent.mkdir()
            env = {'PATH': str(tmux.parent) + ':/usr/bin:/bin'}
            tmux.write_text('#!/bin/sh\necho "no server running on x" >&2\nexit 1\n')
            tmux.chmod(0o755)
            launch.require_no_terminal_agents(root, env)
            tmux.write_text('#!/bin/sh\necho agent\nexit 0\n')
            with self.assertRaisesRegex(ValueError, 'run in terminals') as caught:
                launch.require_no_terminal_agents(root, env)
            self.assertNotIn('cutover', str(caught.exception))

    def test_first_new_history_ref_continues_the_old_history(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / 'repo'
            root.mkdir()
            def git(*args):
                return subprocess.check_output(['git', '-C', str(root), *args], stderr=subprocess.DEVNULL).decode().strip()
            git('init', '-b', 'main')
            git('config', 'user.name', 'Fixture')
            git('config', 'user.email', 'fixture@example.invalid')
            (root / 'README.md').write_text('main')
            git('add', 'README.md')
            git('commit', '-m', 'main')
            git('checkout', '-b', 'bazarlyk-history')
            (root / 'README.md').write_text('previous history')
            git('commit', '-am', 'previous history')
            previous = git('rev-parse', 'HEAD')
            generation = Path(directory) / 'generation'
            (generation / 'authored').mkdir(parents=True)
            (generation / 'authored/manifest.json').write_text(json.dumps({'projects': []}))
            with tarfile.open(generation / 'authored/sources.tar', 'w') as archive:
                archive.add(root / 'README.md', arcname='README.md')
            git('checkout', 'main')
            control = SimpleNamespace(check=lambda: None, remaining_seconds=lambda: 30)
            result = GitVersioner(root).version(generation,
                {'created_at': '2026-11-08T12:00:00Z', 'generation_id': 'fixture'},
                SimpleNamespace(files={}), {}, lambda: None, control)
            self.assertEqual(result['ref'], 'refs/heads/qorqut-history')
            self.assertEqual(git('rev-parse', 'qorqut-history'), previous)
            self.assertEqual(git('rev-parse', 'bazarlyk-history'), previous)

    def test_layout_receipts_preserve_pre_rename_retirement(self):
        from qorqut.agentic.layout_inspection import retained_layout_inventory
        for host in ('bazarlyk', 'qorqut'):
            with self.subTest(host=host):
                path = f'native/app/{host}/agentic/assets/learning-work.md'
                full = 'packages/imported-host-builtins/' + path
                ref = 'imported-host-builtins/learning-work'
                inventory = {'packages': [{'id': 'imported-host-builtins',
                    'entries': [{'id': 'learning-work', 'path': path}], 'files': {path: 'hash'}}],
                    'assets': [{'destination': full}], 'bindings': [{'entry_refs': [ref],
                    'skills': [{'canonical_entry': ref}]}], 'coverage': {'asset_count': 1}}
                result = retained_layout_inventory(inventory, {'ref_map': {}, 'path_map': {}})
                self.assertEqual(result['packages'][0]['entries'], [])
                self.assertEqual(result['packages'][0]['files'], {})
                self.assertEqual(result['assets'], [])
                self.assertEqual(result['bindings'][0], {'entry_refs': [], 'skills': []})
                self.assertEqual(inventory['coverage']['asset_count'], 1)
                self.assertIs(retained_layout_inventory(inventory,
                    {'ref_map': {}, 'path_map': {full: 'retained'}}), inventory)

    def test_historical_inventory_reads_original_instruction_paths(self):
        from qorqut.agentic.inventory import Inventory
        for host in ('bazarlyk', 'qorqut'):
            with self.subTest(host=host):
                inv = Inventory(host_package=host)
                source = SimpleNamespace(id='host')
                supplier = object()
                inv.sources['roles'] = supplier
                path = f'app/{host}/agents/skills/cleanup/SKILL.md'
                self.assertEqual(inv.supplier(source, path),
                    (supplier, 'operations/source-instructions/host/' + path))
                self.assertIn(path, inv.alias_paths('host', f'app/{host}/agents/skills'))
                physical = Inventory(relocated_instructions=False, host_package=host)
                self.assertEqual(physical.supplier(source, path), (source, path))

    def test_historical_instruction_alias_is_validated_exactly(self):
        import base64
        from qorqut.agentic.view import HostAgenticView
        from qorqut.agentic.support import digest
        for host in ('bazarlyk', 'qorqut'):
            path = f'app/{host}/agents/skills/cleanup/SKILL.md'
            target = 'operations/source-instructions/host/' + path
            sources = [{'id': 'host', 'enabled': True}, {'id': 'roles', 'enabled': True}]
            inventory = {'schema_version': 2, 'coverage': {'complete': True},
                'source_digest': digest(sources), 'sources': sources, 'diagnostics': [], 'bindings': [],
                'packages': [{'id': 'imported-host-builtins', 'path': 'operations/imported-host-builtins',
                    'native': {'enabled': True}, 'entries': [], 'files': {'native/' + path: {
                    'sha256': digest(b'fixture'), 'content_base64': base64.b64encode(b'fixture').decode(),
                    'provenance': {'source_id': 'roles'}}}}],
                'assets': [{'source_id': 'roles', 'path': target, 'package_id': 'imported-host-builtins',
                    'destination': 'operations/imported-host-builtins/native/' + path,
                    'sha256': digest(b'fixture'), 'enabled': True, 'template': False,
                    'native_source': {'source_id': 'host', 'path': path}}]}
            HostAgenticView(None, inventory)
            inventory['assets'][0]['native_source']['path'] = path.replace('cleanup/', 'unknown/')
            with self.assertRaisesRegex(DomainError, 'Invalid instruction source alias'):
                HostAgenticView(None, inventory)

    def test_published_skill_bytes_survive_host_rename(self):
        from qorqut.catalog.packages import load_package, files_digest
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            manifest = {'schema_version': 1, 'id': 'fixture', 'version': '1.0.0',
                'scope_kinds': ['ecosystem'], 'scope_brief': 'ecosystem-agent',
                'brief': 'BRIEF.md', 'default_tool_policy': {},
                'skills': [{'id': 'fixture', 'path': 'skill/SKILL.md'}]}
            (root / 'role.yaml').write_text(json.dumps(manifest))
            (root / 'BRIEF.md').write_text('Fixture')
            (root / 'skill').mkdir()
            for prefix in ('bazarlyk', 'qorqut'):
                skill = root / 'skill/SKILL.md'
                skill.write_text(f'---\nname: {prefix}-role-fixture\ndescription: Fixture\n---\nRead this.')
                before = skill.read_bytes()
                package = load_package(root, 'role.yaml', 'role', None)
                self.assertEqual(package.files['skill/SKILL.md'], before)
                self.assertEqual(package.digest, files_digest(package.files))
                self.assertEqual(package.skills[0]['name'], 'qorqut-role-fixture')
            skill.write_text('---\nname: unrelated-role-fixture\ndescription: Fixture\n---\nRead this.')
            with self.assertRaises(DomainError):
                load_package(root, 'role.yaml', 'role', None)
