"""Scoped skill rules are projected from one catalogue snapshot."""
from pathlib import Path
import shutil
import tempfile
from types import SimpleNamespace as NS
import unittest
from unittest import mock

from qorqut_agentic.layer import AgenticLayer
from qorqut.agentic import skill_rules
from qorqut.agentic.view import HostAgenticView
from qorqut.agents import cleanup_workflow
from qorqut.agents.resolver import AgentConfigResolver
from qorqut.bootstrap import preparation
from qorqut.catalog.packages import files_digest
from qorqut.expert_agents import access
from qorqut_operations.contracts import DomainError

SKILL = b'---\nname: test\ndescription: Test.\n---\nBody\n'


class Rules(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, True)
        self.tree = self.root / 'authored'
        self.layer = AgenticLayer.initialize(self.tree, self.root / 'state')
        pref = self.tree / 'user-preferences'
        pref.mkdir(parents=True)
        (pref / 'agentic.yaml').write_text('schema_version: 1\nid: user-preferences\nname: Preferences\ndescription: Preferences.\nentries:\n  - id: preferences\n    kind: skill\n    description: Preferences.\n    when_to_use: Always.\n    path: SKILL.md\n')
        (pref / 'SKILL.md').write_text('---\nname: preferences\ndescription: Preferences.\n---\nPreferences.\n')
        self.view = HostAgenticView.__new__(HostAgenticView)
        self.view._layer = self.layer
        self.view._bindings = {('role', 'ordubashy'): {'skills': [
            {'native_skill_id': 'calendar', 'canonical_entry': 'imported-role-skills/calendar-entry'}]}}
        known = {'role/imported-role-skills/calendar': 'calendar', skill_rules.CLEANUP_KEY: 'cleanup',
                 **{'extension/demo/' + name: name for name in ('send', 'bad-utf8', 'big', 'empty', 'command')},
                 **{'extension/demo/r%02d' % n: 'test' for n in range(17)}}
        patch = mock.patch.object(skill_rules, 'known_skills', return_value=known)
        patch.start()
        self.addCleanup(patch.stop)

    def rule(self, key, text):
        path = self.tree / 'user-preferences' / (skill_rules.PREFIX + key + '.md')
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text)

    def test_the_global_cap_is_320_kb(self):
        self.assertEqual(skill_rules.MAX_TOTAL_BYTES, 320 * 1024)

    def test_keys(self):
        self.assertEqual(skill_rules.native_key(self.view, 'role', 'ordubashy', 'calendar'),
                         'role/imported-role-skills/calendar')
        self.assertEqual(skill_rules.extension_key('whatsapp', 'send'), 'extension/whatsapp/send')
        with self.assertRaises(DomainError):
            skill_rules.native_key(self.view, 'role', 'ordubashy', 'missing')

    def test_insertion_and_hash(self):
        key = 'role/imported-role-skills/calendar'
        self.rule(key, b'Always check the date.')
        applied, status = self.view.consistent(lambda: skill_rules.apply_rules(self.view, {key: {'SKILL.md': SKILL}}))
        files, meta = applied[key]
        self.assertEqual(status[key]['status'], 'applied')
        self.assertEqual(meta, {'key': key, 'hash': skill_rules.content_hash(b'Always check the date.')})
        self.assertEqual(SKILL.rstrip() + b'\n\n## Owner preferences\nThe owner\'s preferences for this skill '
                      b'(user-preferences/scoped/skills/role/imported-role-skills/calendar.md). '
                      b'Keep every required step, permission and Signoff above; if one conflicts with a step above, ask the owner.\n\n'
                      b'Always check the date.\n', files['SKILL.md'])
        self.assertNotEqual(files_digest(files), files_digest({'SKILL.md': SKILL}))

    @mock.patch.object(skill_rules, 'MAX_TOTAL_BYTES', 32 * 1024)
    def test_bad_rules_and_limit(self):
        samples = {'bad-utf8': b'\xff', 'big': b'a' * 2049, 'empty': b' \n', 'command': b'!`id`'}
        for name, value in samples.items():
            self.rule('extension/demo/' + name, value)
        keys = ['extension/demo/' + name for name in samples]
        skills = {key: {'SKILL.md': SKILL} for key in keys}
        result, statuses = self.view.consistent(lambda: skill_rules.apply_rules(self.view, skills))
        for key in keys:
            self.assertEqual(result[key], (skills[key], None))
            self.assertEqual(statuses[key]['status'], 'invalid')
            self.assertTrue(statuses[key]['reason'])
        keys = ['extension/demo/r%02d' % n for n in range(17)]
        for key in reversed(keys):
            self.rule(key, b'x' * 2048)
        result, statuses = self.view.consistent(lambda: skill_rules.apply_rules(self.view, {k: {'SKILL.md': SKILL} for k in keys}))
        self.assertTrue(all(result[key][1] for key in keys[:16]))
        self.assertIsNone(result[keys[16]][1])
        self.assertEqual(statuses[keys[16]]['status'], 'over_limit')

    def test_managed_and_preparation_projection(self):
        calendar = 'role/imported-role-skills/calendar'
        extension = 'extension/demo/send'
        self.rule(calendar, b'Use local time.')
        self.rule(extension, b'Ask before sending.')
        self.rule(skill_rules.CLEANUP_KEY, b'Keep drafts.')
        role = NS(kind='role', id='ordubashy', version='1', digest='role',
                  skills=[{'id': 'calendar', 'name': 'calendar'}])
        self.view.skill_files = lambda *args, **kwargs: {'SKILL.md': SKILL.replace(b'name: test', b'name: calendar')}
        self.view.runtime_instructions = lambda: NS(bytes=lambda: b'policy')
        ext_meta = {'id': 'send', 'name': 'send', 'owner': {'kind': 'extension', 'id': 'demo'}}
        resolver = NS(require_agentic_view=lambda: self.view, packages_for_profile=lambda profile: [role],
                      _extension_skills=lambda *args, **kwargs: [(ext_meta.copy(), {'SKILL.md': SKILL})])
        resolver.managed_skills = lambda *args, **kwargs: AgentConfigResolver.managed_skills(resolver, *args, **kwargs)
        profile = NS(data={}, scope=NS(global_capabilities=()))
        with mock.patch.object(cleanup_workflow, 'skill_metadata', return_value={'name': 'cleanup'}), \
             mock.patch.object(cleanup_workflow, 'skill_files', return_value={'SKILL.md': SKILL}), \
             mock.patch('qorqut.bootstrap.qorqbot_guide.skill_files', return_value={}):
            metadata, bodies = resolver.managed_skills(profile, selection={})
            self.assertEqual({m['owner_rules']['key'] for m in metadata}, {calendar, extension, skill_rules.CLEANUP_KEY})
            data = {'tools': [], 'skills': metadata, 'agentic_selection': {},
                    'agentic_catalog_revision': self.view.catalog_revision}
            # AgentProfile is normally constructed from the effective configuration.
            with mock.patch('qorqut.agents.resolver.AgentProfile', return_value=profile):
                projected, hashes = preparation.skill_projection(resolver, data)
            self.assertEqual(hashes, {m['name']: m['materialization_hash'] for m in metadata})
            self.assertEqual(projected['.agents/skills/calendar/SKILL.md'], bodies['calendar']['SKILL.md'])
            self.rule(calendar, b'Use UTC.')
            changed, _ = resolver.managed_skills(profile, selection={})
            self.assertNotEqual(next(m for m in metadata if m['name'] == 'calendar')['materialization_hash'],
                                next(m for m in changed if m['name'] == 'calendar')['materialization_hash'])

    def test_application_reads_only_preferences_and_rule_resources(self):
        import hashlib
        calls = []
        def read_entry(ref):
            calls.append(('entry', ref))
            return {'resources': [{'path': 'other.txt', 'size': 4},
                                  {'path': 'scoped/skills/extension/demo/send.md', 'size': 4}]}
        def read_resources(package, paths, max_bytes):
            calls.append(('resources', package, list(paths)))
            return {path: {'encoding': 'utf-8', 'content': 'rule', 'sha256': hashlib.sha256(b'rule').hexdigest()}
                    for path in paths}
        def read_resource(package, path, max_bytes):
            calls.append(('resource', package, path))
            return {'encoding': 'utf-8', 'content': 'rule', 'sha256': hashlib.sha256(b'rule').hexdigest()}
        def unexpected_list(**kwargs):
            self.fail('application must not list catalog skills')
        view = NS(layer=NS(catalog=NS(read_entry=read_entry, read_resources=read_resources,
                                      read_resource=read_resource, list=unexpected_list)))
        key = 'extension/demo/send'
        with mock.patch.object(skill_rules, 'known_skills', side_effect=AssertionError('unexpected inventory read')):
            result, status = skill_rules.apply_rules(view, {key: {'SKILL.md': SKILL}})
        self.assertEqual(status[key]['status'], 'applied')
        self.assertIn(b'rule', result[key][0]['SKILL.md'])
        self.assertEqual(calls, [('entry', 'user-preferences/preferences'),
                                 ('resources', 'user-preferences', ['scoped/skills/extension/demo/send.md'])])

    @mock.patch.object(skill_rules, 'MAX_TOTAL_BYTES', 32 * 1024)
    def test_unknown_valid_rules_count_towards_global_cap(self):
        for number in range(16):
            self.rule('aaa/unknown/r%02d' % number, b'x' * 2048)
        key = skill_rules.CLEANUP_KEY
        self.rule(key, b'valid')
        result = skill_rules.rules_status(self.view)
        statuses = {item['key']: item['status'] for item in result['rules']}
        self.assertEqual(statuses['aaa/unknown/r00'], 'unknown_skill')
        self.assertEqual(statuses[key], 'over_limit')
        applied, _ = self.view.consistent(lambda: skill_rules.apply_rules(self.view, {key: {'SKILL.md': SKILL}}))
        self.assertIsNone(applied[key][1])

    def test_expert_group_skills(self):
        self.rule('extension/demo/send', b'Ask first.')
        self.view.extension_skills = lambda *args, **kwargs: ([('send', {}, {'entry_id': 'send'}, {'SKILL.md': SKILL})], None)
        resolver = NS(extensions=object(), require_agentic_view=lambda: self.view)
        app = NS(database=None, registry=None)
        with mock.patch.object(access, 'group_grant', return_value=NS(extensions=('demo',))):
            found = access.group_skills(NS(), app, resolver)
        self.assertIn(b'Ask first.', found['send']['SKILL.md'])


class StatusAndAccess(unittest.TestCase):
    def test_known_skill_inventory_and_unknown_rule(self):
        skill = {'native_skill_id': 'calendar', 'canonical_entry': 'imported-role-skills/calendar'}
        binding = {'enabled': True, 'template': False, 'skills': [skill]}
        entries = [{'entry_id': 'send', 'source': {'kind': 'extension', 'extension': 'whatsapp'}},
                   {'entry_id': 'ignored', 'source': {'kind': 'extension', 'extension': 'not-installed'}}]
        resources = [{'path': 'scoped/skills/role/imported-role-skills/calendar.md', 'size': 4},
                     {'path': 'scoped/skills/role/unknown/other.md', 'size': 4}]
        def read_entry(ref):
            return {'resources': resources} if ref == 'user-preferences/preferences' else {'frontmatter': {'name': 'qorqut-role-calendar'}}
        def read_resource(package, path, max_bytes):
            import hashlib
            return {'encoding': 'utf-8', 'content': 'rule', 'sha256': hashlib.sha256(b'rule').hexdigest()}
        catalog = NS(read_entry=read_entry, read_resource=read_resource,
                     list=lambda **kw: {'entries': entries, 'truncated': False})
        view = NS(_bindings={('role', 'ordubashy'): binding}, layer=NS(catalog=catalog),
                  extensions=NS(found=[NS(id='whatsapp')]), consistent=lambda f: f())
        report = skill_rules.rules_status(view)
        skills = {item['key']: item for item in report['skills']}
        rules = {item['key']: item for item in report['rules']}
        self.assertEqual(skills['role/imported-role-skills/calendar']['name'], 'qorqut-role-calendar')
        self.assertTrue(skills['role/imported-role-skills/calendar']['has_rule'])
        self.assertFalse(skills['extension/whatsapp/send']['has_rule'])
        self.assertNotIn('extension/not-installed/ignored', skills)
        self.assertIn(skill_rules.CLEANUP_KEY, skills)
        self.assertEqual(rules['role/unknown/other']['status'], 'unknown_skill')
        self.assertEqual(rules['role/imported-role-skills/calendar']['bytes'], 4)
        self.assertEqual(rules['role/imported-role-skills/calendar']['status'], 'applied')

    def test_operation_only_admits_owner_coordinator_and_applier(self):
        from qorqut.domains.preferences import Preferences
        view = NS(consistent=lambda reader: reader(), layer=None)
        operation = Preferences(NS(require_agentic_view=lambda: view))
        uow = NS(connection=object())
        answer = {'preferences': [], 'skills': [], 'all': {'path': 'user-preferences/SKILL.md', 'bytes': 0, 'limit': 8192}}
        with mock.patch('qorqut.domains.preferences.installation_owner', return_value='owner'), \
             mock.patch('qorqut.domains.preferences.configured_ordubashy', return_value='coordinator'), \
             mock.patch('qorqut.domains.preferences.active_role_holder', return_value='applier'), \
             mock.patch('qorqut.domains.preferences.rules_status', return_value={'rules': [], 'skills': []}), \
             mock.patch('qorqut.domains.preferences._current', return_value=(None, None)):
            for identity in ('owner', 'coordinator', 'applier'):
                self.assertEqual(operation.read(NS(principal_id=identity), {}, None, uow), answer)
            with self.assertRaises(DomainError) as refusal:
                operation.read(NS(principal_id='other'), {}, None, uow)
            self.assertEqual(refusal.exception.code, 'forbidden')
