"""Rule resource paths, per-path diagnostics and batched reads of rule files."""
import hashlib
from pathlib import Path
import shutil
import tempfile
from types import SimpleNamespace as NS
import unittest
from unittest import mock

from qorqut_agentic.errors import AgenticError, InvalidRequestError, RevisionConflictError, UnavailableError
from qorqut_agentic.layer import AgenticLayer
from qorqut_agentic.store import Store

from qorqut.agentic import skill_rules
from qorqut.agentic.view import HostAgenticView

SKILL = b'---\nname: calendar\ndescription: Calendar skill.\n---\nBody\n'
CALENDAR = 'role/imported-role-skills/calendar'
PREFIX = 'user-preferences/scoped/skills/'
PACKAGE = ('schema_version: 1\nid: user-preferences\nname: Preferences\n'
           'description: Preferences.\nentries:\n  - id: preferences\n    kind: skill\n'
           '    description: Preferences.\n    when_to_use: Always.\n    path: SKILL.md\n')


class Fixture(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix='rule reads '))
        self.addCleanup(shutil.rmtree, self.root, True)
        self.tree = self.root / 'authored'
        self.layer = AgenticLayer.initialize(self.tree, self.root / 'state')
        pref = self.tree / 'user-preferences'
        pref.mkdir(parents=True)
        (pref / 'agentic.yaml').write_text(PACKAGE)
        (pref / 'SKILL.md').write_text('---\nname: preferences\ndescription: Preferences.\n---\nPreferences.\n')
        self.view = HostAgenticView.__new__(HostAgenticView)
        self.view._layer = self.layer
        self.view._bindings = {}
        self.known = {CALENDAR: 'qorqut-role-calendar', skill_rules.CLEANUP_KEY: 'qorqut-cleanup'}
        patch = mock.patch.object(skill_rules, 'known_skills', return_value=self.known)
        patch.start()
        self.addCleanup(patch.stop)

    def rule(self, name, text):
        path = self.tree / 'user-preferences' / skill_rules.PREFIX / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text)
        return path

    def status(self):
        return self.view.consistent(lambda: skill_rules.rules_status(self.view))

    def applied(self, key=CALENDAR, files=None):
        return self.view.consistent(lambda: skill_rules.apply_rules(self.view, {key: files or {'SKILL.md': SKILL}}))

    def counted(self):
        counts = {'connections': 0}
        real_connect = Store.connect

        def connect(store, *args, **kwargs):
            counts['connections'] += 1
            return real_connect(store, *args, **kwargs)

        patch = mock.patch.object(Store, 'connect', connect)

        class Counted:
            def __enter__(self_inner):
                patch.start()
                return counts

            def __exit__(self_inner, *exc):
                patch.stop()
                return False

        return Counted()


class SiblingPaths(Fixture):
    def test_bare_name_alone_is_not_a_rule_and_keeps_its_own_invalid_row(self):
        self.rule(CALENDAR, b'Bare body.')
        report = self.status()
        self.assertEqual(report['rules'],
                         [{'key': CALENDAR, 'path': PREFIX + CALENDAR, 'bytes': 10,
                           'status': 'invalid', 'reason': 'not_markdown'}])
        self.assertFalse({row['key']: row for row in report['skills']}[CALENDAR]['has_rule'])
        result, statuses = self.applied()
        self.assertEqual(result[CALENDAR], ({'SKILL.md': SKILL}, None))
        self.assertNotIn(CALENDAR, statuses)
        self.assertEqual(self.view.consistent(lambda: skill_rules.read_rules(self.view)), {})

    def test_both_siblings_keep_a_row_each_and_only_markdown_is_a_rule(self):
        self.rule(CALENDAR, b'Bare body.')
        self.rule(CALENDAR + '.md', b'Markdown body.')
        report = self.status()
        self.assertEqual([(row['key'], row['path'], row['bytes'], row['status'], row['reason'])
                          for row in report['rules']],
                         [(CALENDAR, PREFIX + CALENDAR, 10, 'invalid', 'not_markdown'),
                          (CALENDAR, PREFIX + CALENDAR + '.md', 14, 'applied', None)])
        self.assertTrue({row['key']: row for row in report['skills']}[CALENDAR]['has_rule'])
        result, statuses = self.applied()
        self.assertEqual(result[CALENDAR][1]['key'], CALENDAR)
        self.assertIn(b'Markdown body.', result[CALENDAR][0]['SKILL.md'])
        self.assertNotIn(b'Bare body.', result[CALENDAR][0]['SKILL.md'])
        self.assertEqual(statuses[CALENDAR]['status'], 'applied')

    def test_both_enumeration_orders_give_the_same_rows(self):
        resources = [{'path': 'scoped/skills/extension/demo/calendar', 'size': 10},
                     {'path': 'scoped/skills/extension/demo/calendar.txt', 'size': 4},
                     {'path': 'scoped/skills/extension/demo/calendar.md', 'size': 7}]
        bodies = {'scoped/skills/extension/demo/calendar.md': b'Markdown+'}
        outcomes = []
        for ordered in (resources, list(reversed(resources))):
            catalog = NS(
                read_entry=lambda ref, ordered=ordered: {'resources': ordered},
                read_resources=lambda package, paths, max_bytes: {
                    path: {'encoding': 'utf-8', 'content': bodies[path].decode(),
                           'sha256': hashlib.sha256(bodies[path]).hexdigest()}
                    for path in paths},
            )
            view = NS(layer=NS(catalog=catalog), consistent=lambda read: read())
            outcomes.append(skill_rules.rules_status(view))
        self.assertEqual(outcomes[0], outcomes[1])
        rows = outcomes[0]['rules']
        self.assertEqual([row['path'] for row in rows],
                         ['user-preferences/scoped/skills/extension/demo/calendar',
                          'user-preferences/scoped/skills/extension/demo/calendar.md',
                          'user-preferences/scoped/skills/extension/demo/calendar.txt'])
        self.assertEqual([(row['key'], row['status'], row['reason']) for row in rows],
                         [('extension/demo/calendar', 'invalid', 'not_markdown'),
                          ('extension/demo/calendar', 'unknown_skill', 'No installed skill has this key'),
                          ('extension/demo/calendar.txt', 'invalid', 'not_markdown')])
        self.assertEqual({row['key']: row['has_rule'] for row in outcomes[0]['skills']},
                         {CALENDAR: False, skill_rules.CLEANUP_KEY: False})

    def test_other_suffix_sibling_is_its_own_invalid_row(self):
        self.rule(CALENDAR + '.txt', b'plain text')
        self.rule(CALENDAR + '.md', b'Markdown body.')
        report = self.status()
        self.assertEqual([(row['key'], row['path'], row['status'], row['reason']) for row in report['rules']],
                         [(CALENDAR, PREFIX + CALENDAR + '.md', 'applied', None),
                          (CALENDAR + '.txt', PREFIX + CALENDAR + '.txt', 'invalid', 'not_markdown')])

    def test_invalid_markdown_still_exists_for_correction(self):
        self.rule(CALENDAR + '.md', b'')
        report = self.status()
        self.assertEqual([(row['key'], row['bytes'], row['status'], row['reason']) for row in report['rules']],
                         [(CALENDAR, 0, 'invalid', 'Preferences are empty')])
        self.assertTrue({row['key']: row for row in report['skills']}[CALENDAR]['has_rule'])
        result, statuses = self.applied()
        self.assertEqual(result[CALENDAR], ({'SKILL.md': SKILL}, None))
        self.assertEqual(statuses[CALENDAR]['status'], 'invalid')

    @mock.patch.object(skill_rules, 'MAX_TOTAL_BYTES', 5)
    def test_bare_sibling_consumes_no_allowance(self):
        self.rule(CALENDAR, b'x' * 100)
        self.rule(CALENDAR + '.md', b'12345')
        rows = {row['path']: row for row in self.status()['rules']}
        self.assertEqual(rows[PREFIX + CALENDAR + '.md']['status'], 'applied')
        self.assertEqual(rows[PREFIX + CALENDAR]['status'], 'invalid')
        result, _ = self.applied()
        self.assertIn(b'12345', result[CALENDAR][0]['SKILL.md'])

    def test_returned_diagnostics_are_independent_between_calls(self):
        self.rule(CALENDAR, b'Bare body.')
        first = self.status()
        first['rules'][0]['status'] = 'mutated'
        self.assertEqual(self.status()['rules'][0]['status'], 'invalid')
        self.rule(CALENDAR + '.md', b'Markdown body.')
        result, statuses = self.applied(files={'SKILL.md': b'No front matter.'})
        self.assertEqual(statuses[CALENDAR]['status'], 'invalid')
        self.assertEqual(self.status()['rules'][1]['status'], 'applied')
        self.assertEqual(result[CALENDAR], ({'SKILL.md': b'No front matter.'}, None))


class BatchedReads(Fixture):
    def test_reading_160_rule_resources_uses_one_store_connection(self):
        paths = []
        for number in range(160):
            paths.append(skill_rules.PREFIX + 'extension/demo/r%03d.md' % number)
            self.rule(paths[-1].removeprefix(skill_rules.PREFIX), ('rule %03d' % number).encode())
        with self.view.read_snapshot():
            with self.counted() as one:
                first = self.layer.catalog.read_resources('user-preferences', paths[:1], max_bytes=2048)
            with self.counted() as many:
                result = self.layer.catalog.read_resources('user-preferences', paths, max_bytes=2048)
        self.assertEqual(one['connections'], 1)
        self.assertEqual(many['connections'], 1)
        self.assertEqual(len(result), 160)
        self.assertEqual(first[paths[0]]['content'], 'rule 000')
        self.assertEqual(result[paths[159]]['content'], 'rule 159')

    def test_rule_status_reads_do_not_grow_with_rule_count(self):
        self.rule(CALENDAR + '.md', b'One rule.')
        with self.view.read_snapshot():
            with self.counted() as small:
                report = skill_rules.rules_status(self.view)
        self.assertEqual([row['key'] for row in report['rules']], [CALENDAR])
        for number in range(159):
            self.rule('extension/demo/r%03d.md' % number, ('rule %03d' % number).encode())
        with self.view.read_snapshot():
            with self.counted() as large:
                report = skill_rules.rules_status(self.view)
        self.assertEqual(len(report['rules']), 160)
        self.assertEqual(small['connections'], large['connections'])

    def test_repeated_evaluation_in_one_snapshot_agrees_and_a_new_snapshot_sees_a_change(self):
        self.rule(CALENDAR + '.md', b'First rule.')
        with self.view.read_snapshot():
            rules, statuses = skill_rules.evaluate(self.view)
            again = skill_rules.evaluate(self.view)
            self.assertEqual((rules, statuses), again)
            self.assertEqual(skill_rules.read_rules(self.view), rules)
        self.rule(CALENDAR + '.md', b'Changed rule.')
        with self.view.read_snapshot():
            changed, changed_statuses = skill_rules.evaluate(self.view)
        self.assertEqual(rules[CALENDAR][0], b'First rule.')
        self.assertEqual(changed[CALENDAR][0], b'Changed rule.')
        self.assertEqual(changed_statuses[CALENDAR]['bytes'], 13)

    def test_a_rule_changed_during_a_snapshot_is_a_conflict_for_that_path(self):
        paths = [skill_rules.PREFIX + CALENDAR + '.md', skill_rules.PREFIX + 'extension/demo/other.md']
        self.rule(CALENDAR + '.md', b'First rule.')
        self.rule('extension/demo/other.md', b'Other rule.')
        captured = {}
        with self.assertRaises(RevisionConflictError):
            with self.layer.catalog.read_snapshot():
                self.rule(CALENDAR + '.md', b'Second rule.')
                captured['result'] = self.layer.catalog.read_resources('user-preferences', paths, max_bytes=2048)
        self.assertEqual(captured['result'][paths[0]]['error']['code'], 'revision_conflict')
        self.assertEqual(captured['result'][paths[1]]['content'], 'Other rule.')

    def test_per_path_errors_are_what_read_resource_raises(self):
        missing = skill_rules.PREFIX + 'extension/demo/none.md'
        self.rule(CALENDAR + '.md', b'12')
        with self.view.read_snapshot():
            result = self.layer.catalog.read_resources('user-preferences', [missing], max_bytes=2048)
            with self.assertRaises(AgenticError) as missing_error:
                self.layer.catalog.read_resource('user-preferences', missing, max_bytes=2048)
            limited = self.layer.catalog.read_resources('user-preferences', [skill_rules.PREFIX + CALENDAR + '.md'],
                                                        max_bytes=1)
            with self.assertRaises(AgenticError) as limit_error:
                self.layer.catalog.read_resource('user-preferences', skill_rules.PREFIX + CALENDAR + '.md', max_bytes=1)
        self.assertEqual(result[missing]['error'], {'code': missing_error.exception.code,
                                                    'message': missing_error.exception.message,
                                                    'details': missing_error.exception.details})
        self.assertEqual(limited[skill_rules.PREFIX + CALENDAR + '.md']['error'],
                         {'code': limit_error.exception.code, 'message': limit_error.exception.message,
                          'details': limit_error.exception.details})
        self.assertEqual(self.layer.catalog.read_resources('user-preferences', []), {})

    def test_invalid_batch_arguments_and_package_raise(self):
        with self.assertRaises(InvalidRequestError):
            self.layer.catalog.read_resources('user-preferences', 'not-a-list')
        with self.assertRaises(AgenticError) as unsafe:
            self.layer.catalog.read_resources('user-preferences', ['../escape'])
        self.assertEqual(unsafe.exception.code, 'unsafe_path')
        with self.assertRaises(InvalidRequestError):
            self.layer.catalog.read_resources('user-preferences', [], max_bytes=0)
        with self.assertRaises(UnavailableError):
            self.layer.catalog.read_resources('user-preferences', [], selection={'package_ids': ['other']})
        with self.assertRaises(InvalidRequestError):
            self.layer.catalog.read_resources('bad id', [], selection=None)


if __name__ == '__main__':
    unittest.main()
