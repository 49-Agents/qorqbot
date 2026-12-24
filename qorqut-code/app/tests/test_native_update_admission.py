"""Legacy selections at update admission and direct service start."""
from contextlib import redirect_stderr
import io
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from qorqut.bootstrap import native_update_check, treg_carry_over
from qorqut.extensions import validate_entries
from qorqut.service import main as service_main


OLD = {'factory': 'qorqut_treg.extension:create', 'config': {'lookup_ceiling_usd': 0.25}}
CALENDAR = {'factory': 'qorqut_google_calendar.extension:create', 'config': {}}
KEY = '-'.join(('made', 'up', 'treg', 'key', 'for', 'tests'))


class LegacySelectionTests(unittest.TestCase):
    def test_backup_includes_treg_and_context_paths(self):
        from qorqut.bootstrap.native_update_carry import BACKUP_PATHS

        for path in ('private/extensions/treg', 'operations/context-graph', 'operations/.runtime/context'):
            self.assertIn(path, BACKUP_PATHS)

    def test_backup_includes_the_email_engines_private_folder(self):
        from qorqut.bootstrap.native_update_carry import BACKUP_PATHS

        self.assertIn('private/extensions/mail', BACKUP_PATHS)

    def test_the_view_drops_treg_and_the_retired_calendar_entry(self):
        from qorqut.bootstrap.legacy_selection import effective_entries

        original = [CALENDAR, OLD]
        view = effective_entries(original)
        self.assertEqual(view, [])
        self.assertEqual(original, [CALENDAR, OLD])
        self.assertEqual(validate_entries(view), ())

    def test_the_view_drops_the_old_entry_of_every_converted_extension_and_nothing_else(self):
        from qorqut.bootstrap.legacy_selection import effective_entries

        converted = [{'factory': factory, 'config': {}} for factory in (
            'qorqut_treg.extension:create', 'qorqut_openrouter.extension:create', 'qorqut_slack.extension:create',
            'qorqut_whatsapp.extension:create', 'qorqut_google.extension:create',
            'qorqut_google_calendar.extension:create', 'qorqut_fastmail.extension:create')]
        other = {'factory': 'qorqut_paper.extension:create', 'config': {}}
        odd = [{'factory': ['not', 'a', 'string']}, 'not a mapping', {'config': {}}]
        self.assertEqual(effective_entries([*converted, other, *odd]), [other, *odd])
        self.assertEqual(effective_entries('not a list'), 'not a list')

    def test_the_store_check_reads_the_effective_selection_without_writing(self):
        with tempfile.TemporaryDirectory() as directory:
            instance = Path(directory)
            config = instance / 'config/extensions.json'
            config.parent.mkdir(mode=0o700)
            config.write_text(json.dumps({'extensions': [OLD]}))
            config.chmod(0o600)
            before = config.read_bytes()
            paths = SimpleNamespace(instance_root=instance, database=instance / 'database')
            with mock.patch('qorqut.extensions.installed_selection', return_value=object()) as selected, \
                    mock.patch('qorqut.composition.extension_tables.recorded', return_value=()), \
                    mock.patch('qorqut.composition.assembly.host_assembly', return_value=object()), \
                    mock.patch('qorqut.composition.assembly.open_database'):
                native_update_check.check_store(paths)
            self.assertEqual(selected.call_args.args[0], {'extensions': []})
            self.assertEqual(config.read_bytes(), before)


class SelectionRead(Exception):
    pass


class DirectServiceTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.instance = Path(temporary.name) / 'instance'
        (self.instance / 'config').mkdir(mode=0o700, parents=True)
        self.instance.chmod(0o700)
        self.config = self.instance / 'config/extensions.json'
        self.key = self.instance / 'config/treg-key'
        self.events = []
        self.selected = []

    def write_selection(self, entries):
        self.config.write_text(json.dumps({'extensions': entries}))
        self.config.chmod(0o600)

    def write_key(self):
        self.key.write_text(KEY + '\n')
        self.key.chmod(0o600)

    def start_until_selection(self, carry=None, selection_path=None):
        def pending(_paths, _selection):
            self.events.append('pending')

        def selected(configuration):
            self.events.append('selection')
            self.selected.append(configuration)
            raise SelectionRead

        actual_carry = treg_carry_over.carry_over
        def observed_carry(instance):
            self.events.append('carry')
            return (carry or actual_carry)(instance)

        with mock.patch.object(service_main, 'instance_paths_from_arguments',
                               return_value=SimpleNamespace(instance_root=self.instance)), \
                mock.patch('qorqut.bootstrap.extension_install.require_complete'), \
                mock.patch('qorqut.bootstrap.extension_change.apply_pending', side_effect=pending), \
                mock.patch('qorqut.bootstrap.treg_carry_over.carry_over', side_effect=observed_carry) as called, \
                mock.patch('qorqut.extensions.installed_selection', side_effect=selected):
            with self.assertRaises(SelectionRead):
                service_main.main(['--workspace', str(self.instance), '--extensions-config',
                                   str(selection_path or self.config)])
        return called

    def test_legacy_selection_is_carried_before_pending_and_selection(self):
        self.write_selection([OLD])
        self.write_key()
        called = self.start_until_selection()
        called.assert_called_once_with(self.instance)
        self.assertEqual(self.events, ['carry', 'pending', 'selection'])
        self.assertEqual(self.selected, [{'extensions': []}])
        folder = self.instance / 'private/extensions/treg'
        self.assertEqual(json.loads((folder / 'setup.json').read_text()), {'key': KEY})
        self.assertEqual(json.loads((folder / 'settings.json').read_text()), {'lookup_ceiling_usd': 0.25})
        self.assertFalse(self.key.exists())

    def test_no_legacy_selection_or_key_does_not_call_carry(self):
        self.write_selection([])
        called = self.start_until_selection()
        called.assert_not_called()
        self.assertEqual(self.events, ['pending', 'selection'])

    def test_a_key_alone_calls_carry(self):
        self.write_selection([])
        self.write_key()
        called = self.start_until_selection()
        called.assert_called_once_with(self.instance)
        self.assertEqual(self.events, ['carry', 'pending', 'selection'])

    def test_an_explicit_non_instance_selection_skips_carry(self):
        self.write_selection([OLD])
        alternate = self.instance.parent / 'other-selection.json'
        alternate.write_text(json.dumps({'extensions': []}))
        alternate.chmod(0o600)
        called = self.start_until_selection(selection_path=alternate)
        called.assert_not_called()
        self.assertEqual(self.events, ['pending', 'selection'])
        self.assertEqual(json.loads(self.config.read_text()), {'extensions': [OLD]})

    def test_unexpected_carry_failure_does_not_stop_start_or_expose_it(self):
        self.write_selection([OLD])
        def fail(_instance):
            raise RuntimeError(KEY)
        errors = io.StringIO()
        with redirect_stderr(errors):
            self.start_until_selection(carry=fail)
        self.assertNotIn(KEY, errors.getvalue())
        self.assertEqual(errors.getvalue().strip(), treg_carry_over.TREG_CARRY_FAILED)
        self.assertEqual(self.events, ['carry', 'pending', 'selection'])
