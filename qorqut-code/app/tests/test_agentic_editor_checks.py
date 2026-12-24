"""The dashboard editor refuses changes that the host or installer would later reject."""
import base64
import hashlib
from pathlib import Path
import re
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

import no_real_clients  # noqa: F401
import instance_template
import installed_instance
import qorqut_agentic
from qorqut.agentic import editor_recovery
from qorqut.agentic.editor_checks import check_change
from qorqut.agentic.installation import initialize_installation, open_installation, prepare_installation
from qorqut.agentic.layout_inspection import read_legacy_tree
from qorqut.agents.preferences import load_preferences
from qorqut.agents.resolver import AgentConfigResolver
from qorqut.bootstrap import email_guidance
from qorqut_system import private_files
import test_agentic_layer_browse as browse

DEFAULTS = Path(qorqut_agentic.__file__).parent / 'resources' / 'defaults' / 'user-preferences'
MANIFEST = 'user-preferences/agentic.yaml'
SKILL = 'user-preferences/SKILL.md'


class EditorCase(unittest.TestCase):
    """The real editor endpoints over a layer that holds the shipped preferences entry."""
    read = browse.AgenticLayerBrowseTest.read
    save = browse.AgenticLayerBrowseTest.save
    create = browse.AgenticLayerBrowseTest.create
    delete = browse.AgenticLayerBrowseTest.delete

    def setUp(self):
        browse.AgenticLayerBrowseTest.setUp(self)
        for name in ('agentic.yaml', 'SKILL.md'):
            (self.layer.root / 'user-preferences' / name).write_bytes((DEFAULTS / name).read_bytes())
        self.commit()

    def commit(self):
        self.layer.history.git.run(['add', '-A'])
        self.layer.history.git.run(['commit', '-q', '-m', 'Fixture'])

    def sha(self, path):
        return hashlib.sha256((self.layer.root / path).read_bytes()).hexdigest()

    def assert_refused(self, send, path):
        target = self.layer.root / path
        before = target.read_bytes() if target.exists() else None
        head = self.layer.history._head()
        result = send()
        self.assertEqual(result.json().get('error', {}).get('code'), 'validation_error', result.text)
        self.assertEqual(target.read_bytes() if target.exists() else None, before)
        self.assertEqual(self.layer.history._head(), head)
        self.assertEqual(self.layer.history.git.run(['status', '--porcelain']).stdout, b'')

    def preferences(self):
        view = SimpleNamespace(layer=self.layer, consistent=lambda read: read())
        return load_preferences(view).text


class PreferencesCheckTest(EditorCase):
    def test_changes_that_break_the_canonical_preferences_are_refused(self):
        other = self.layer.root / 'user-preferences/other/SKILL.md'
        other.parent.mkdir()
        other.write_text('---\nname: other\n---\n- other\n')
        self.commit()
        manifest = (self.layer.root / MANIFEST).read_text()
        for label, path, content in (
                ('blank body', SKILL, ' \n'),
                ('no entries', MANIFEST, manifest.split('entries:')[0] + 'entries: []\n'),
                ('redirected', MANIFEST, manifest.replace('path: SKILL.md', 'path: other/SKILL.md')),
                ('other kind', MANIFEST, manifest.replace('kind: skill', 'kind: instruction'))):
            with self.subTest(label):
                self.assert_refused(lambda: self.save(path, content, self.sha(path)), path)
        for path in (SKILL, MANIFEST):
            with self.subTest(delete=path):
                self.assert_refused(lambda: self.delete(path, self.sha(path)), path)

    def test_legitimate_preference_changes_and_conflicts_are_unchanged(self):
        stale = self.save(SKILL, ' ', '0' * 64)
        self.assertEqual(stale.json()['error']['code'], 'revision_conflict', stale.text)
        body = '---\nname: preferences\n---\n- Prefer short answers.\n'
        result = self.save(SKILL, body, self.sha(SKILL))
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(self.preferences(), body)
        rule = 'user-preferences/scoped/skills/core/overseer/learning-application.md'
        result = self.create(rule, '- A scoped rule.\n')
        self.assertEqual(result.status_code, 200, result.text)


class PathCheckTest(EditorCase):
    def test_paths_the_installer_refuses_cannot_be_written_but_can_be_deleted(self):
        deep = 'user-preferences/' + 'a/' * 62
        for path in ('user-preferences/example.key', 'plugins/demo/secrets.json',
                     'user-preferences/node_modules/note.md', deep + 'a/note.md'):
            with self.subTest(create=path):
                self.assert_refused(lambda: self.create(path, 'new'), path)
        self.assertEqual(self.create(deep + 'note.md', 'new').status_code, 200)

        tracked = 'user-preferences/old.token'
        (self.layer.root / tracked).write_text('old\n')
        self.commit()
        self.assert_refused(lambda: self.save(tracked, 'new', self.sha(tracked)), tracked)
        result = self.delete(tracked, self.sha(tracked))
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(read_legacy_tree(self.layer.root, 'user-preferences')[1], [])


class UnreadableJournalTest(EditorCase):
    def test_reads_answer_and_writes_are_refused(self):
        journal = Path(self.layer.catalog.ctx.store.state_dir) / editor_recovery.JOURNAL
        journal.write_text('{')
        with self.assertLogs('qorqut.agentic.browse_http', level='ERROR'):
            result = self.read(SKILL)
        self.assertEqual(result.status_code, 200, result.text)
        self.assertNotEqual(self.save(SKILL, 'changed', self.sha(SKILL)).status_code, 200)
        journal.unlink()
        self.assertEqual(self.save(SKILL, 'changed', self.sha(SKILL)).status_code, 200)


class PluginSkillCheckTest(EditorCase):
    """The installed email plugin's skill, bound by the real installation inventory."""

    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        export = installed_instance.export()
        paths = instance_template._paths(Path(tmp.name) / 'instance', export)
        with private_files.private_umask():
            initialize_installation(paths, prepare_installation(str(export), ()))
        self.layer, view = open_installation(paths, ())
        self.runtime.agentic_layer, self.runtime.agentic_view = self.layer, view

    def test_a_bound_plugin_skill_stays_a_managed_skill(self):
        package = 'plugins/imported-email-management/'
        folder = package + 'native/skills/email-management/'
        skill, manifest = folder + 'SKILL.md', package + 'agentic.yaml'
        body = (self.layer.root / skill).read_text()
        name = 'name: qorqut-plugin-email-management\n'
        self.assertIn(name, body)
        for label, content in (('extra field', body.replace(name, name + 'allowed-tools: Bash\n')),
                               ('wrong name', body.replace(name, 'name: other\n')),
                               ('wrong type', body.replace(name, 'name: [other]\n')),
                               ('substitution', body + '\n!`id`\n')):
            with self.subTest(label):
                self.assert_refused(lambda: self.save(skill, content, self.sha(skill)), skill)
        for path, content in ((folder + 'notes.txt', '!`id`\n'), (folder + 'run.py', 'print()\n')):
            with self.subTest(create=path):
                self.assert_refused(lambda: self.create(path, content), path)

        for path in (skill, manifest):
            with self.subTest(delete=path):
                self.assert_refused(lambda: self.delete(path, self.sha(path)), path)

        listed = (self.layer.root / manifest).read_text()
        self.assertIn('native/skills/email-management/SKILL.md', listed)
        (self.layer.root / (package + 'other')).mkdir()
        (self.layer.root / (package + 'other/SKILL.md')).write_text(body)
        self.commit()
        moved = listed.replace('native/skills/email-management/SKILL.md', 'other/SKILL.md')
        self.assert_refused(lambda: self.save(manifest, moved, self.sha(manifest)), manifest)

        for result in (self.save(skill, body + '\nAsk before sending.\n', self.sha(skill)),
                       self.create(folder + 'notes.md', 'A note.\n'),
                       self.create(folder + 'examples/run.py', 'print()\n')):
            self.assertEqual(result.status_code, 200, result.text)
        bad = folder + 'old.py'
        (self.layer.root / bad).write_text('print()\n')
        self.commit()
        self.assert_refused(lambda: self.save(skill, body, self.sha(skill)), skill)
        for result in (self.delete(bad, self.sha(bad)), self.save(skill, body, self.sha(skill))):
            self.assertEqual(result.status_code, 200, result.text)
        guide = package + 'guidance/email/SKILL.md'
        result = self.save(guide, 'My mail instructions.\n' + (self.layer.root / guide).read_text(), self.sha(guide))
        self.assertEqual(result.status_code, 200, result.text)

    def test_email_skill_is_checked_after_rendering(self):
        package_dir = 'plugins/imported-email-management/'
        folder = package_dir + 'native/skills/email-management/'
        skill = folder + 'SKILL.md'
        body = (self.layer.root / skill).read_text()
        view = self.runtime.agentic_view
        home = str(email_guidance.home(None, agentic_view=view))
        placeholder = email_guidance.PLACEHOLDER
        self.assertGreater(len(home), len(placeholder))

        def with_description(description):
            updated, count = re.subn(r'^description: .*$', 'description: ' + description, body, count=1, flags=re.M)
            self.assertEqual(count, 1)
            return updated

        prefix = 'Read ' + placeholder + ' '
        too_long = prefix + 'a' * (601 - len(prefix.replace(placeholder, home)))
        self.assertLessEqual(len(too_long), 600)
        self.assertEqual(len(too_long.replace(placeholder, home)), 601)
        self.assert_refused(lambda: self.save(skill, with_description(too_long), self.sha(skill)), skill)

        with mock.patch.object(email_guidance, 'home', return_value=home + '/!`id`'):
            self.assert_refused(lambda: self.create(folder + 'notes.md', placeholder + '\n'), folder + 'notes.md')
        self.assert_refused(lambda: self.create(folder + 'notes.md', '{{UNKNOWN}}\n'), folder + 'notes.md')

        fits = prefix + 'a' * (600 - len(prefix.replace(placeholder, home)))
        self.assertEqual(len(fits.replace(placeholder, home)), 600)
        result = self.save(skill, with_description(fits), self.sha(skill))
        self.assertEqual(result.status_code, 200, result.text)

        package = SimpleNamespace(
            kind='plugin', id=email_guidance.PLUGIN_ID, version='3.2.0', digest='source',
            skills=[{'id': email_guidance.SKILL_ID, 'name': 'qorqut-plugin-email-management'}],
            files={email_guidance.SUBTREE + '/SKILL.md': b''},
        )
        resolver = SimpleNamespace(
            require_agentic_view=lambda: view, paths=None,
            packages_for_profile=lambda profile: [package],
            _extension_skills=lambda *args, **kwargs: [],
        )
        metadata, _ = AgentConfigResolver.managed_skills(resolver, SimpleNamespace(data={}), selection={})
        entry = next(item for item in metadata if item['name'] == 'qorqut-plugin-email-management')
        self.assertEqual(entry['description'], fits.replace(placeholder, home))

        other_body = ('---\nname: qorqut-plugin-demo\ndescription: ' + too_long + '\n---\n{{UNKNOWN}}\n')
        other_view = SimpleNamespace(
            _bindings={('plugin', 'demo'): {'template': False, 'skills': [
                {'native_skill_id': 'demo', 'canonical_entry': 'demo/demo'}]}},
            _packages={'demo': {'path': 'plugins/demo'}},
            _entries={'demo/demo': {'path': 'skills/demo/SKILL.md'}},
        )
        check_change(self.layer, other_view, {
            'op': 'create', 'path': 'plugins/demo/skills/demo/SKILL.md',
            'content_base64': base64.b64encode(other_body.encode()).decode('ascii'),
        })


if __name__ == '__main__':
    unittest.main()
