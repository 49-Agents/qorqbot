"""The service's own start carries an installation made before Google came under the extension contract over to it before the
selection is read, and only when the selection still names the Google connection or the retired Google Calendar extension."""
from contextlib import redirect_stderr
import io
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from qorqut.bootstrap import google_carry_over
from qorqut.service import main as service_main

OLD = {'factory': 'qorqut_google.extension:create', 'config': {}}
RETIRED = {'factory': 'qorqut_google_calendar.extension:create', 'config': {}}
OTHER = {'factory': 'qorqut_paper.extension:create', 'config': {}}   # an extension that is not carried over
OWN_CALENDAR = {'connections': {'main': {'provider': 'google', 'email': 'owner@example.test'}}}


class SelectionRead(Exception):
    pass


class ServiceStartTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.instance = Path(temporary.name) / 'instance'
        (self.instance / 'config').mkdir(mode=0o700, parents=True)
        self.instance.chmod(0o700)
        self.config = self.instance / 'config/extensions.json'
        self.events = []
        self.selected = []

    def write_selection(self, entries):
        self.config.write_text(json.dumps({'extensions': entries}))
        self.config.chmod(0o600)

    def start_until_selection(self, carry=None, selection_path=None):
        def pending(_paths, _selection):
            self.events.append('pending')

        def selected(configuration):
            self.events.append('selection')
            self.selected.append(configuration)
            raise SelectionRead

        actual_carry = google_carry_over.carry_over

        def observed_carry(instance):
            self.events.append('carry')
            return (carry or actual_carry)(instance)

        with mock.patch.object(service_main, 'instance_paths_from_arguments',
                               return_value=SimpleNamespace(instance_root=self.instance)), \
                mock.patch('qorqut.bootstrap.extension_install.require_complete'), \
                mock.patch('qorqut.bootstrap.extension_change.apply_pending', side_effect=pending), \
                mock.patch('qorqut.bootstrap.google_carry_over.carry_over', side_effect=observed_carry) as called, \
                mock.patch('qorqut.extensions.installed_selection', side_effect=selected):
            with self.assertRaises(SelectionRead):
                service_main.main(['--workspace', str(self.instance), '--extensions-config',
                                   str(selection_path or self.config)])
        return called

    def test_a_legacy_selection_is_carried_before_pending_and_selection(self):
        for entry in (OLD, RETIRED):
            with self.subTest(entry['factory']):
                self.events.clear()
                self.selected.clear()
                self.write_selection([OTHER, entry])
                called = self.start_until_selection()
                called.assert_called_once_with(self.instance)
                self.assertEqual(self.events, ['carry', 'pending', 'selection'])
                self.assertEqual(self.selected, [{'extensions': [OTHER]}])

    def test_a_calendar_only_installation_gets_the_marker_before_the_selection_is_read(self):
        self.write_selection([RETIRED])
        calendar = self.instance / 'config/calendar.json'
        calendar.write_text(json.dumps(OWN_CALENDAR))
        calendar.chmod(0o600)
        self.start_until_selection()
        marker = self.instance / 'private/extensions/google' / google_carry_over.CALENDAR_ONLY_FILE
        self.assertEqual(json.loads(marker.read_text()), {'format': 1})
        self.assertEqual(self.events, ['carry', 'pending', 'selection'])

    def test_no_legacy_selection_does_not_call_carry(self):
        self.write_selection([OTHER])
        called = self.start_until_selection()
        called.assert_not_called()
        self.assertEqual(self.events, ['pending', 'selection'])

    def test_an_explicit_selection_that_is_not_the_instances_own_skips_carry(self):
        self.write_selection([OLD])
        alternate = self.instance.parent / 'other-selection.json'
        alternate.write_text(json.dumps({'extensions': []}))
        alternate.chmod(0o600)
        called = self.start_until_selection(selection_path=alternate)
        called.assert_not_called()
        self.assertEqual(self.events, ['pending', 'selection'])
        self.assertEqual(json.loads(self.config.read_text()), {'extensions': [OLD]})

    def test_an_unexpected_carry_failure_does_not_stop_the_start_or_expose_a_value(self):
        self.write_selection([OLD])

        def fail(_instance):
            raise RuntimeError('a-made-up-client-secret-for-tests')
        errors = io.StringIO()
        with redirect_stderr(errors):
            self.start_until_selection(carry=fail)
        self.assertNotIn('a-made-up-client-secret-for-tests', errors.getvalue())
        self.assertEqual(errors.getvalue().strip(), google_carry_over.GOOGLE_CARRY_FAILED)
        self.assertEqual(self.events, ['carry', 'pending', 'selection'])


if __name__ == '__main__':
    unittest.main()
