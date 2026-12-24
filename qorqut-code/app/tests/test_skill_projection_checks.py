"""Native plugin originals are checked before owner preferences are projected."""
from pathlib import Path
import shutil
import tempfile
from types import SimpleNamespace as NS
import unittest
from unittest import mock

from qorqut_agentic.layer import AgenticLayer
from qorqut.agentic.view import HostAgenticView
from qorqut.agents import cleanup_workflow
from qorqut.agents import resolver as resolver_module
from qorqut.agents.resolver import AgentConfigResolver
from qorqut.catalog.packages import files_digest
from qorqut_operations.contracts import DomainError


class ProjectionChecks(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, True)
        self.tree = self.root / 'authored'
        layer = AgenticLayer.initialize(self.tree, self.root / 'state')
        plugin = self.tree / 'plugins' / 'demo'
        self.skill = plugin / 'skills' / 'greeting'
        self.skill.mkdir(parents=True)
        (plugin / 'agentic.yaml').write_text('''schema_version: 1
id: demo
name: Demo
description: Demo plugin.
entries:
  - id: greeting
    kind: skill
    description: Greeting.
    when_to_use: Greeting.
    path: skills/greeting/SKILL.md
''')
        pref = self.tree / 'user-preferences'
        pref.mkdir(parents=True)
        (pref / 'agentic.yaml').write_text('''schema_version: 1
id: user-preferences
name: Preferences
description: Preferences.
entries:
  - id: preferences
    kind: skill
    description: Preferences.
    when_to_use: Always.
    path: SKILL.md
''')
        (pref / 'SKILL.md').write_text('---\nname: preferences\ndescription: Preferences.\n---\nPreferences.\n')
        self.original = b'---\nname: qorqut-plugin-greeting\ndescription: Greeting.\n---\nHello.\n'
        (self.skill / 'SKILL.md').write_bytes(self.original)
        self.view = HostAgenticView.__new__(HostAgenticView)
        self.view._layer = layer
        self.view._bindings = {('plugin', 'demo'): {'enabled': True, 'template': False, 'skills': [
            {'native_skill_id': 'greeting', 'canonical_entry': 'demo/greeting'}]}}
        self.view._entries = {'demo/greeting': {'kind': 'skill', 'path': 'skills/greeting/SKILL.md'}}
        self.package = NS(kind='plugin', id='demo', version='1', digest='source',
                          skills=[{'id': 'greeting', 'name': 'qorqut-plugin-greeting'}])
        self.resolver = NS(require_agentic_view=lambda: self.view, packages_for_profile=lambda profile: [self.package],
                           _extension_skills=lambda *args, **kwargs: [])
        self.profile = NS(data={})
        self.rule_path = pref / 'scoped/skills/plugin/demo/greeting.md'

    def project(self, *, selection=None, in_effect=()):
        with mock.patch.object(cleanup_workflow, 'skill_metadata', return_value={'name': 'cleanup', 'digest': 'source-cleanup'}), \
             mock.patch.object(cleanup_workflow, 'skill_files', return_value={'SKILL.md': self.original}):
            return AgentConfigResolver.managed_skills(self.resolver, self.profile,
                                                      selection=selection or {'package_ids': ['demo']}, in_effect=in_effect)

    def test_invalid_originals_are_refused_with_and_without_rule(self):
        cases = [
            (self.original.replace(b'description: Greeting.', b'description: Greeting.\nextra: value'), None),
            (self.original.replace(b'qorqut-plugin-greeting', b'wrong'), None),
            (self.original.replace(b'qorqut-plugin-greeting', b'[wrong]'), None),
            (self.original.replace(b'description: Greeting.', b'description: 42'), None),
            (self.original + b'!`command`\n', None),
            (self.original, ('notes.txt', b'!`command`')),
            (self.original, ('script.py', b'print(1)')),
        ]
        for has_rule in (False, True):
            if has_rule:
                self.rule_path.parent.mkdir(parents=True, exist_ok=True)
                self.rule_path.write_text('Be brief.')
            for body, resource in cases:
                with self.subTest(has_rule=has_rule, body=body, resource=resource):
                    (self.skill / 'SKILL.md').write_bytes(body)
                    if resource:
                        (self.skill / resource[0]).write_bytes(resource[1])
                    try:
                        with self.assertRaises(DomainError) as caught:
                            self.project()
                        self.assertEqual(caught.exception.code, 'invalid_agentic_skill')
                    finally:
                        if resource:
                            (self.skill / resource[0]).unlink()

    def test_valid_example_and_rejected_optional_rule(self):
        example = self.skill / 'examples' / 'example.py'
        example.parent.mkdir()
        example.write_text('print(1)')
        self.rule_path.parent.mkdir(parents=True)
        self.rule_path.write_text('!`command`')
        metadata, bodies = self.project()
        name = self.package.skills[0]['name']
        self.assertEqual(bodies[name]['SKILL.md'], self.original)
        self.assertEqual(bodies[name]['examples/example.py'], b'print(1)')
        self.assertNotIn('owner_rules', next(item for item in metadata if item['name'] == name))

    def test_each_final_body_is_hashed_once(self):
        extension = self.tree / 'plugins' / 'extra'
        skill = extension / 'skills' / 'send'
        skill.mkdir(parents=True)
        (extension / 'agentic.yaml').write_text('''schema_version: 1
id: extra
name: Extra
description: Extra extension.
entries:
  - id: send
    kind: skill
    description: Send.
    when_to_use: Sending.
    path: skills/send/SKILL.md
''')
        (skill / 'SKILL.md').write_text('---\nname: qorqut-plugin-send\ndescription: Send.\n---\nSend.\n')
        self.rule_path.parent.mkdir(parents=True)
        self.rule_path.write_text('Be brief.')
        self.resolver.extensions = NS()
        self.resolver._extension_skills = lambda *args, **kwargs: AgentConfigResolver._extension_skills(
            self.resolver, *args, **kwargs)
        with mock.patch.object(resolver_module, 'files_digest', wraps=files_digest) as digest:
            metadata, bodies = self.project(selection={'package_ids': ['demo', 'extra']},
                                            in_effect=[('extra', '1', 'extension-source')])
        self.assertEqual(digest.call_count, len(metadata))
        for item in metadata:
            self.assertEqual(item['materialization_hash'], files_digest(bodies[item['name']]))
        by_name = {item['name']: item for item in metadata}
        self.assertEqual(by_name['cleanup']['digest'], 'source-cleanup')
        self.assertEqual(by_name['qorqut-plugin-greeting']['digest'], 'source')
        self.assertEqual(by_name['qorqut-plugin-send']['digest'], 'extension-source')
        self.assertIn(b'Be brief.', bodies['qorqut-plugin-greeting']['SKILL.md'])
