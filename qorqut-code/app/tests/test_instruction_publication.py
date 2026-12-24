"""Cross-store receipt checks, including native plugin IDs distinct from catalogue packages."""
import json
import os
import sys
import sqlite3
import unittest
from contextlib import nullcontext
from types import SimpleNamespace as NS

from qorqut_agentic.overseer.applications import Applications
from qorqut_operations.contracts import DomainError
from qorqut.agentic.view import HostAgenticView
from qorqut.experience.instructions import Instructions


class PublicationTests(unittest.TestCase):
    def test_command_checks_capture_both_streams_and_preserve_the_output_bound(self):
        from qorqut_agentic.overseer.checks import _command
        def run(code, maximum):
            return _command([sys.executable, '-c', code], os.getcwd(), dict(os.environ), 10, maximum)

        status, output, problem = run('import sys; print("before"); print("after", file=sys.stderr)', 100)
        self.assertEqual((status, problem), (0, None))
        self.assertIn('before', output)
        self.assertIn('after', output)
        _, output, problem = run('print("a" * 2048)', 20)
        self.assertEqual(problem, 'command output exceeded bound')
        self.assertLessEqual(len(output), 20)

    def test_native_plugin_binding_and_finalized_paths_must_agree(self):
        for native, package in (('email-management', 'imported-email-management'),
                                ('agent-terminal-control', 'imported-terminal-control')):
            with self.subTest(plugin=native):
                path = f'plugins/{package}/native/SKILL.md'
                edit = {'path': path, 'target_ref': f'{native}/instruction'}
                app = {'agreement_ref': {'signoff_id': 'choice'}, 'plan': {'changes': [edit]},
                       'merge': {'change_id': 'change', 'base': 'a'*40, 'merged_commit': 'b'*40},
                       'delta_id': 'delta', 'accepted_revision': 1, 'plan_revision': 2}
                file = {'path': path, 'commit': 'b'*40}
                event = {'kind': 'overseer_publication', 'change_id': 'change', 'files': [file],
                         'details': {'application_id': 'app', 'delta_id': 'delta', 'candidate_commit': 'b'*40}}
                applications = NS(get={'app': app}.get, publication_checks_passed=lambda *a: True)
                overseer = NS(applications=applications, deltas={'delta': {'decision': 'accepted', 'accepted_revision': 1}})
                layer = NS(changes={'change': {'change': event}}, instance_id='instance', overseer=overseer)
                view = object.__new__(HostAgenticView)
                view._layer = layer
                view._bindings = {('plugin', native): {'package_id': package, 'enabled': True, 'template': False}}
                service = Instructions(NS(runtime=NS(agentic_layer=layer, agentic_view=view)))
                args = {'subject_kind': 'proposal', 'application_id': 'app', 'revision': 'b'*40}
                subject = {'target_kind': 'plugin', 'target_name': native}
                evidence = service.publication(args, subject)
                self.assertEqual(evidence['change_id'], 'change')
                self.assertEqual(evidence['post_merge_checks'], 'passed')
                file['path'] = 'plugins/other/SKILL.md'
                with self.assertRaises(DomainError) as wrong_change:
                    service.publication(args, subject)
                self.assertEqual(wrong_change.exception.code, 'stale_revision')
                edit['path'] = file['path']  # misleading target_ref still names the right plugin
                with self.assertRaises(DomainError) as wrong_target:
                    service.publication(args, subject)
                self.assertEqual(wrong_target.exception.code, 'validation_error')

    def test_checks_are_bound_to_the_publication_and_most_recent_matching_run(self):
        conn = sqlite3.connect(':memory:')
        self.addCleanup(conn.close)
        conn.row_factory = sqlite3.Row
        conn.executescript("""
            CREATE TABLE delta_applications(id,plan_revision,merge);
            CREATE TABLE overseer_plan_revisions(application_id,revision,record);
            CREATE TABLE overseer_publications(application_id,change_id,candidate_commit,candidate_tree,stage);
            CREATE TABLE overseer_application_events(application_id,id,record);
            INSERT INTO delta_applications VALUES('app',1,'{"change_id":"change","merged_commit":"commit"}');
            INSERT INTO overseer_plan_revisions VALUES('app',1,'{"checks":[{"id":"test","kind":"command","phase":"post_merge"}]}');
            INSERT INTO overseer_publications VALUES('app','change','commit','tree','merged');
        """)
        apps = Applications(NS(store=NS(reader=lambda: nullcontext(conn))))
        def passed():
            return apps.publication_checks_passed('app', 'change')

        def check(identity, status, tree='tree'):
            run = {'id': identity, 'plan_revision': 1, 'phase': 'post_merge', 'checked_commit': 'commit',
                   'checked_tree': tree, 'state': status, 'receipts': [{'check_id': 'test', 'kind': 'command',
                   'outcome': status, 'finished_at': 'now'}]}
            conn.execute("INSERT INTO overseer_application_events VALUES('app',?,?)",
                         (identity, json.dumps({'type': 'check_run', 'check_run': run})))

        self.assertFalse(passed())
        check('1', 'passed')
        self.assertTrue(passed())
        self.assertFalse(apps.publication_checks_passed('app', 'other'))
        check('2', 'failed')
        self.assertFalse(passed())
        check('3', 'passed', tree='different')
        self.assertFalse(passed())
        check('4', 'uncertain')
        self.assertFalse(passed())
